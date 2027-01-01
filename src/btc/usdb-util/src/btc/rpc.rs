use bitcoincore_rpc::bitcoin::{Amount, Block, BlockHash, OutPoint, ScriptBuf, Transaction, Txid};
use bitcoincore_rpc::{Auth, Client, RpcApi};
use std::sync::{Arc, RwLock};

use super::read_retry::{ReadError, ReadRetry};

struct ClientConfig {
    rpc_url: String,
    auth: Auth,
}

#[derive(Clone)]
pub struct BTCRpcClient {
    config: Arc<ClientConfig>,
    client: Arc<RwLock<Option<Arc<Client>>>>,
    read_retry: Option<ReadRetry>,
}

impl BTCRpcClient {
    /// Resolve historical amounts without adding full-evidence requirements to legacy callers.
    pub fn get_block_input_values(
        &self,
        height: u32,
        block: &Block,
    ) -> Result<std::collections::HashMap<OutPoint, Amount>, String> {
        self.read_block_undo(height, block, super::prevout::parse_block_input_values)
    }

    /// Load complete spent scripts, values and creation heights without txindex or live UTXOs.
    /// Missing block/undo data and chain changes are retryable availability errors.
    pub fn get_block_prevouts(
        &self,
        height: u32,
        block: &Block,
    ) -> Result<super::BlockPrevouts, String> {
        self.read_block_undo(height, block, super::prevout::parse_block_prevouts)
    }

    // Anchor both sides of the read to the caller's exact block. Never return partial evidence.
    fn read_block_undo<T>(
        &self,
        height: u32,
        block: &Block,
        parse: impl FnOnce(u32, &Block, serde_json::Value) -> Result<T, String>,
    ) -> Result<T, String> {
        let hash = block.block_hash();
        let result = (|| {
            if self.get_block_hash(height)? != hash {
                return Err("Requested input block is no longer canonical".to_string());
            }
            let response: serde_json::Value = self
                .read_rpc(&format!("getblock verbosity=3 hash={hash}"), |client| {
                    client.call("getblock", &[serde_json::json!(hash), serde_json::json!(3)])
                })?;
            let evidence = parse(height, block, response)?;
            if self.get_block_hash(height)? != hash {
                return Err("Canonical input block changed during retrieval".to_string());
            }
            Ok(evidence)
        })();
        result.map_err(|error: String| {
            let msg = format!(
                "Historical block inputs unavailable: height={height}, hash={hash}, error={error}"
            );
            error!("{msg}");
            msg
        })
    }

    pub fn new(rpc_url: String, auth: Auth) -> Result<Self, String> {
        /*
        // We should not create the client here, as the auth cookie file may not exists because bitcoind not started yet
        // We should create the client on demand and update it when error occurs
        let client = Client::new(&rpc_url, auth.clone()).map_err(|e| {
            let msg = format!("Failed to create BTC RPC client: {}", e);
            error!("{}", msg);
            msg
        })?;
        */

        let ret = Self {
            config: Arc::new(ClientConfig { rpc_url, auth }),
            client: Arc::new(RwLock::new(None)),
            read_retry: None,
        };

        Ok(ret)
    }

    /// Enable native-bootstrap retries for block count, hash and payload reads only.
    /// Each read has at most six attempts, with 2/4/8/16/20 second cancellable backoffs.
    /// In-flight requests retain the transport timeout; normal service clients stay unchanged.
    pub fn with_native_bootstrap_retries(
        mut self,
        cancelled: Arc<std::sync::atomic::AtomicBool>,
    ) -> Self {
        self.read_retry = Some(ReadRetry::new(cancelled));
        self
    }

    /// Retry transient runtime reads at most three times, with 1/2 second backoff.
    /// Queueing and retry admission share a 60-second budget; in-flight IO retains its
    /// transport timeout. Clones share cancellation, counters and an outage gate.
    pub fn with_runtime_read_retries(mut self) -> Self {
        self.read_retry = Some(ReadRetry::runtime(Arc::new(
            std::sync::atomic::AtomicBool::new(false),
        )));
        self
    }

    /// Cancel queued reads and retry waits during service shutdown.
    pub fn cancel_pending_reads(&self) {
        if let Some(retry) = &self.read_retry {
            retry.cancel();
        }
    }

    /// Snapshot cumulative application-level read/retry counters.
    pub fn read_stats(&self) -> super::RpcReadStats {
        self.read_retry
            .as_ref()
            .map(ReadRetry::stats)
            .unwrap_or_default()
    }

    /// Poll once; availability scheduling belongs to the service's outer backoff.
    pub fn poll_block_height(&self) -> Result<u32, String> {
        let mut client = self.clone();
        client.read_retry = None;
        client.get_latest_block_height()
    }

    /// Check an idle canonical anchor without nesting data-read retry delays.
    pub fn poll_block_hash(&self, height: u32) -> Result<BlockHash, String> {
        let mut client = self.clone();
        client.read_retry = None;
        client.get_block_hash(height)
    }

    // Retry below all parsing/canonical checks and database writes, so a recovered read
    // resumes its caller rather than re-running an import, replay batch or origin scan.
    fn read_rpc<T>(
        &self,
        operation: &str,
        call: impl Fn(&Client) -> Result<T, bitcoincore_rpc::Error>,
    ) -> Result<T, String> {
        let attempt = || {
            let client = self.client().map_err(|message| ReadError {
                message,
                transient: false,
            })?;
            call(&client).map_err(|error| {
                self.on_error(&error);
                ReadError::from(error)
            })
        };
        let result = match &self.read_retry {
            Some(retry) => retry.run(operation, attempt),
            None => attempt().map_err(|error| error.message),
        };
        result.map_err(|error| {
            if error.starts_with("Native bootstrap RPC cancelled: operation=") {
                return error;
            }
            let msg = format!("{operation} failed: {error}");
            error!("{msg}");
            msg
        })
    }

    fn update_client(&self) -> Result<(), String> {
        let new_client =
            Client::new(&self.config.rpc_url, self.config.auth.clone()).map_err(|e| {
                let msg = format!("Failed to update BTC RPC client: {}", e);
                error!("{}", msg);
                msg
            })?;

        let arc_client = Arc::new(new_client);

        let mut write_guard = self.client.write().unwrap();
        *write_guard = Some(arc_client);

        info!("BTC RPC client updated successfully.");
        Ok(())
    }

    fn client(&self) -> Result<Arc<Client>, String> {
        {
            let read_guard = self.client.read().unwrap();
            if let Some(client) = &*read_guard {
                return Ok(client.clone());
            }
        }

        // In some case the client will create multiple times, it's ok
        let msg = "BTC RPC client is not initialized, attempting to update.".to_string();
        warn!("{}", msg);
        self.update_client()?;

        let read_guard = self.client.read().unwrap();
        if let Some(client) = &*read_guard {
            return Ok(client.clone());
        }

        Err("Failed to initialize BTC RPC client.".to_string())
    }

    fn is_auth_cookie(&self) -> bool {
        matches!(self.config.auth, Auth::CookieFile(_))
    }

    fn on_error(&self, error: &bitcoincore_rpc::Error) {
        if let bitcoincore_rpc::Error::JsonRpc(bitcoincore_rpc::jsonrpc::Error::Transport(
            _transport_err,
        )) = error
        {
            // Transport error occurred, the bitcoind node might be restart with new auth cookie
            // file. Try to recreate the client so the latest cookie gets picked up.
            if self.is_auth_cookie() {
                let _ = self.update_client();
            }
        }
    }

    pub fn get_latest_block_height(&self) -> Result<u32, String> {
        self.read_rpc("get_block_count", |client| client.get_block_count())
            .map(|count| count as u32)
    }

    pub fn get_block_hash(&self, block_height: u32) -> Result<BlockHash, String> {
        self.read_rpc(&format!("get_block_hash height={block_height}"), |client| {
            client.get_block_hash(block_height as u64)
        })
    }

    /// Read one bounded range in height order. JSON-RPC maps responses by id, not wire order.
    pub fn get_block_hashes(&self, start: u32, end: u32) -> Result<Vec<BlockHash>, String> {
        use bitcoincore_rpc::jsonrpc;
        if start > end || end - start >= 128 {
            return Err("Expected 1..=128 canonical block hashes".to_string());
        }
        let params: Vec<_> = (start..=end).map(|h| jsonrpc::arg([h])).collect();
        self.read_rpc(
            &format!("get_block_hashes start={start} end={end}"),
            |client| {
                let rpc = client.get_jsonrpc_client();
                let requests: Vec<_> = params
                    .iter()
                    .map(|p| rpc.build_request("getblockhash", Some(p)))
                    .collect();
                rpc.send_batch(&requests)?
                    .into_iter()
                    .map(|reply| {
                        Ok(reply
                            .ok_or(jsonrpc::Error::WrongBatchResponseSize)?
                            .result::<BlockHash>()?)
                    })
                    .collect()
            },
        )
    }

    pub fn get_block_by_hash(&self, block_hash: &BlockHash) -> Result<Block, String> {
        self.read_rpc(&format!("get_block hash={block_hash}"), |client| {
            client.get_block(block_hash)
        })
    }

    pub fn get_block(&self, block_height: u32) -> Result<Block, String> {
        // First get the block hash for the given height
        let hash = self.get_block_hash(block_height)?;

        // Now get the block using the hash
        self.get_block_by_hash(&hash)
    }

    pub async fn get_blocks(
        &self,
        start_height: u32,
        end_height: u32,
    ) -> Result<Vec<Block>, String> {
        assert!(end_height >= start_height);
        let count = (end_height - start_height + 1) as usize;
        let mut handles = Vec::with_capacity(count);

        self.client()?;
        for height in start_height..=end_height {
            let handle = tokio::task::spawn_blocking({
                let client = self.clone();
                move || client.get_block(height)
            });
            handles.push(handle);
        }

        let results_of_handles = futures::future::join_all(handles).await;

        let mut blocks = Vec::with_capacity(count);
        for result in results_of_handles {
            match result {
                Ok(Ok(block)) => {
                    blocks.push(block);
                }
                Ok(Err(e)) => {
                    let msg = format!("Failed to get block: {}", e);
                    error!("{}", msg);
                    return Err(msg);
                }
                Err(e) => {
                    let msg = format!("Task join error: {}", e);
                    error!("{}", msg);
                    return Err(msg);
                }
            }
        }

        Ok(blocks)
    }

    // Get UTXO details for a given outpoint, maybe spent already
    // So we should get it from transaction and then parse it
    pub fn get_utxo(&self, outpoint: &OutPoint) -> Result<(ScriptBuf, Amount), String> {
        let ret = self
            .client()?
            .get_raw_transaction(&outpoint.txid, None)
            .map_err(|e| {
                self.on_error(&e);

                let msg = format!(
                    "Failed to get raw transaction for outpoint: {} {}",
                    outpoint, e
                );
                error!("{}", msg);
                msg
            })?;

        if outpoint.vout as usize >= ret.output.len() {
            let msg = format!("Invalid vout index for outpoint: {}", outpoint);
            error!("{}", msg);
            return Err(msg);
        }

        let tx_out = ret.output.get(outpoint.vout as usize).unwrap();
        Ok((tx_out.script_pubkey.clone(), tx_out.value))
    }

    pub fn get_transaction(&self, txid: &Txid) -> Result<Transaction, String> {
        self.client()?.get_raw_transaction(txid, None).map_err(|e| {
            self.on_error(&e);

            let msg = format!("Failed to get raw transaction {}: {}", txid, e);
            error!("{}", msg);
            msg
        })
    }

    pub fn get_transactions(&self, txids: &[Txid]) -> Result<Vec<Transaction>, String> {
        use rayon::prelude::*;

        let ret: Vec<Result<Transaction, String>> = txids
            .par_iter()
            .map(|txid| self.get_transaction(txid))
            .collect();

        let mut txs = Vec::with_capacity(txids.len());
        for r in ret {
            let transcation = r?;
            txs.push(transcation);
        }

        Ok(txs)
    }
}

pub type BTCRpcClientRef = std::sync::Arc<BTCRpcClient>;

#[cfg(test)]
mod tests {
    use super::*;
    use crate::BTCConfig;
    use bitcoincore_rpc::bitcoin::Address;
    use bitcoincore_rpc::bitcoin::Txid;
    use std::str::FromStr;

    #[test]
    #[ignore = "requires a reachable Bitcoin Core mainnet RPC service"]
    fn test_btc_client() {
        let config = BTCConfig::default();
        let rpc_url = config.rpc_url();
        let auth = config.auth();

        let client_result = BTCRpcClient::new(rpc_url, auth);
        assert!(client_result.is_ok());

        let client = client_result.unwrap();
        let height_result = client.get_latest_block_height();
        assert!(height_result.is_ok());
        let height = height_result.unwrap();
        println!("Latest block height: {}", height);

        // Test get utxo with a known outpoint (this may fail if the outpoint doesn't exist in the test environment)
        let txid =
            Txid::from_str("adc4b0b0dd51518d5246ecf6aa91550a19b8d86b9dfca525b97bce18dabffc05")
                .unwrap();
        let outpoint = OutPoint::new(txid, 0);
        let utxo_result = client.get_utxo(&outpoint);
        match utxo_result {
            Ok((script, amount)) => {
                println!("UTXO Script: {:?}", script);
                let address =
                    Address::from_script(&script, bitcoincore_rpc::bitcoin::Network::Bitcoin)
                        .expect("Invalid script");
                println!("UTXO Address: {}", address);
                assert_eq!(address.to_string(), "1CMb4HTBRQtweVanz79nfZmKXTDBcJC7Uu");

                println!("UTXO Amount: {}", amount);
                assert_eq!(amount.to_sat(), 61550000);
            }
            Err(e) => {
                println!("Failed to get UTXO: {}", e);
            }
        }

        // Get another utxo in current tx but out of range
        let outpoint = OutPoint::new(txid, 3);
        let utxo_result = client.get_utxo(&outpoint);
        assert!(utxo_result.is_err());

        // Test get_blocks
        let start_height = 790000;
        let end_height = 790002;

        let rt = tokio::runtime::Builder::new_multi_thread()
            .enable_all()
            .max_blocking_threads(256)
            .build()
            .unwrap();

        rt.block_on(async {
            let begin_tick = std::time::Instant::now();
            let blocks_result = client.get_blocks(start_height, end_height).await;
            assert!(blocks_result.is_ok());
            let blocks = blocks_result.unwrap();
            assert_eq!(blocks.len() as u32, end_height - start_height + 1);
            let end_tick = std::time::Instant::now();
            println!("Time taken to get blocks: {:?}", end_tick - begin_tick);
        });

        // Use get_block to verify
        let begin_tick = std::time::Instant::now();
        for height in start_height..=end_height {
            let _block = client.get_block(height).unwrap();
            //assert_eq!(block, blocks[(height - start_height) as usize]);
        }
        let end_tick = std::time::Instant::now();
        println!(
            "Time taken to get blocks individually: {:?}",
            end_tick - begin_tick
        );
    }
}
