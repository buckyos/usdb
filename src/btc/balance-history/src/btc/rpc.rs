use super::client::BTCClient;
use super::client::BTCClientType;
use bitcoincore_rpc::bitcoin::{Amount, Block, BlockHash, OutPoint, ScriptBuf};
use usdb_util::BTCRpcClient;

#[async_trait::async_trait]
impl BTCClient for BTCRpcClient {
    fn get_type(&self) -> BTCClientType {
        BTCClientType::RPC
    }

    fn init(&self) -> Result<(), String> {
        // Just try to get latest block height to verify the connection
        let height = self.get_latest_block_height()?;
        info!(
            "BTC RPC client initialized, latest block height: {}",
            height
        );

        Ok(())
    }

    fn stop(&self) -> Result<(), String> {
        self.cancel_pending_reads();
        info!("BTC RPC client stopped.");

        Ok(())
    }

    fn on_sync_complete(&self, _block_height: u32) -> Result<(), String> {
        // Do nothing for RPC client
        Ok(())
    }

    fn poll_block_height(&self) -> Result<u32, String> {
        self.poll_block_height()
    }
    fn poll_block_hash(&self, height: u32) -> Result<BlockHash, String> {
        self.poll_block_hash(height)
    }
    fn read_stats(&self) -> usdb_util::RpcReadStats {
        self.read_stats()
    }

    fn get_latest_block_height(&self) -> Result<u32, String> {
        self.get_latest_block_height()
    }

    fn get_block_hash(&self, block_height: u32) -> Result<BlockHash, String> {
        self.get_block_hash(block_height)
    }

    fn get_block_hashes(&self, start: u32, end: u32) -> Result<Vec<BlockHash>, String> {
        self.get_block_hashes(start, end)
    }

    fn get_block_by_hash(&self, block_hash: &BlockHash) -> Result<Block, String> {
        self.get_block_by_hash(block_hash)
    }

    fn get_block_by_height(&self, block_height: u32) -> Result<Block, String> {
        self.get_block(block_height)
    }

    fn load_block_range(&self, start: u32, end: u32) -> Result<Vec<Block>, String> {
        if start > end {
            return Err("Invalid RPC block range".to_string());
        }
        // The shared transport/retry gate already serializes reads. Avoid queueing a task per
        // block; an exhausted or cancelled read stops the range before requesting its suffix.
        (start..=end).map(|height| self.get_block(height)).collect()
    }

    async fn get_blocks(&self, start_height: u32, end_height: u32) -> Result<Vec<Block>, String> {
        self.get_blocks(start_height, end_height).await
    }

    fn get_utxo(&self, outpoint: &OutPoint) -> Result<(ScriptBuf, Amount), String> {
        self.get_utxo(outpoint)
    }
}
