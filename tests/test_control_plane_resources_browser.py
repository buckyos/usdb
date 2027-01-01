"""Opt-in browser coverage for resource freshness, failures, capacity warnings and mobile layout."""
import json
import time
from common.control_plane_web import console_server, default_report
from common.resource_observation import resource_observation


def main():
    from playwright.sync_api import expect, sync_playwright
    report = default_report()
    report['host_resources'] = resource_observation()
    report['monitor'] = dict(schema_version='usdb-node-monitor:v2', state='running', storage='available',
                             updated_at_ms=report['observed_at_ms'], alerts=[], events=[], notifications='running',
                             disk_health=dict(status='unavailable', at_ms=report['observed_at_ms'],
                                              reason_code='JOURNAL_PERMISSION', errors=[]))
    with console_server(report) as (origin, token, snapshot, report), sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport=dict(width=1440, height=1100))
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.goto(origin + '/?lang=zh-CN')
        page.get_by_label('访问令牌').fill(token)
        page.get_by_role('button', name='登录', exact=True).click()
        panel = page.get_by_role('region', name='主机资源', exact=True)
        expect(panel).to_contain_text('23.5%', timeout=15000)
        expect(panel).to_contain_text('24.0 GiB / 64.0 GiB')
        expect(panel).to_contain_text('210.5%')
        expect(panel).to_contain_text('容器未运行')
        expect(panel).to_contain_text('磁盘余量紧张')
        expect(panel).to_contain_text('400.0 GiB · 统计超时（上次成功统计）')
        expect(panel.get_by_text('/data', exact=True)).to_have_count(1)
        monitor = page.get_by_role('region', name='节点监控', exact=True)
        expect(monitor).to_contain_text('检查监控服务的系统日志读取权限')
        expect(monitor).not_to_contain_text('未发现匹配错误')
        panel.screenshot(path='/tmp/usdb-console-resources-panel.png')
        page.screenshot(path='/tmp/usdb-console-resources-desktop.png', full_page=True)
        page.set_viewport_size(dict(width=390, height=844))
        assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth'), 'Resource panel mobile overflow'
        page.screenshot(path='/tmp/usdb-console-resources-mobile.png', full_page=True)
        # Resource failures do not remove node progress or make missing metrics zero.
        report['monitor']['disk_health'] = dict(status='available', at_ms=report['observed_at_ms'],
                                                errors=[dict(code='io_error', count=2)], truncated=True)
        report['host_resources']['containers'] = dict(status='unavailable', items=[])
        snapshot.write_text(json.dumps(report))
        page.get_by_role('button', name='刷新', exact=True).click()
        expect(panel).to_contain_text('容器采样失败', timeout=15000)
        expect(monitor).to_contain_text('io_error × 2（已达采样上限）')
        expect(panel).to_contain_text('24.0 GiB / 64.0 GiB')
        expect(page.get_by_role('status').first).to_contain_text('采集正常')
        bitcoin = page.get_by_role('article', name='Bitcoin 最新区块同步')
        for phase, message in (('rpc_timeout', 'Bitcoin RPC 采样超时'), ('probe_timeout', 'Bitcoin 探测程序超时')):
            report['components'] = [dict(id='bitcoin', state='STARTING', display_state='UNAVAILABLE',
                                         observation_unavailable=True, progress_phase=phase)]
            snapshot.write_text(json.dumps(report))
            page.get_by_role('button', name='刷新', exact=True).click()
            expect(bitcoin).to_contain_text(message, timeout=15000)
            expect(bitcoin).not_to_contain_text('启动中')
            expect(bitcoin).not_to_contain_text('935,100')
        report['components'] = default_report()['components']
        snapshot.write_text(json.dumps(report))
        page.get_by_role('button', name='刷新', exact=True).click()
        expect(bitcoin).to_contain_text('935,100', timeout=15000)
        expect(bitcoin).not_to_contain_text('超时')
        report['observed_at_ms'] = int(time.time() * 1000) - 130000
        snapshot.write_text(json.dumps(report))
        page.reload()
        expect(panel).to_contain_text('资源采样已过期或采集不可用', timeout=15000)
        expect(panel).to_contain_text('历史观测')
        expect(monitor).not_to_contain_text('io_error × 2')
        expect(panel.get_by_text('磁盘余量紧张', exact=True)).to_have_count(0)
        expect(page.get_by_role('region', name='节点监控', exact=True)).to_contain_text('刷新网页不会启动采集进程')
        # Older observers remain compatible and get a specific upgrade instruction.
        report.pop('host_resources')
        report['observed_at_ms'] = int(time.time() * 1000)
        snapshot.write_text(json.dumps(report))
        page.reload()
        expect(panel).to_contain_text('暂无资源采样', timeout=15000)
        assert not errors, errors
        browser.close()
    print('Resource browser regression passed: host/container values, disk warnings, cached partial scans, refresh, stale observations, old observer, mobile')


if __name__ == '__main__':
    main()
