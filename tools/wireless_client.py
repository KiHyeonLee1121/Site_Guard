"""Open the dashboard and receive events over one Wi-Fi SSH connection."""

import argparse
import ipaddress
import json
from pathlib import Path
import subprocess
import sys
from threading import Thread
import time
from urllib.request import urlopen
import webbrowser

from event_receiver import EventStore, create_server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', default=str(Path(__file__).with_name('connection.private.json')))
    parser.add_argument('--no-browser', action='store_true')
    args = parser.parse_args()
    config_path = Path(args.config).resolve()
    settings = json.loads(config_path.read_text(encoding='utf-8-sig'))
    address = settings['jetson_wifi_ip']
    parsed = ipaddress.ip_address(address)
    if parsed.is_loopback or address.startswith('192.168.55.') or parsed.version != 4:
        raise ValueError('Use the Jetson Wi-Fi IPv4 address; USB fallback is disabled')
    directory = config_path.parent / 'received-events'
    directory.mkdir(exist_ok=True)
    status_path = config_path.parent / 'wireless-status.json'
    store = EventStore(directory)
    receiver = create_server(store, settings['receiver_token'], 8770)
    thread = Thread(target=receiver.serve_forever, daemon=True)
    thread.start()
    url = 'http://127.0.0.1:8081/'
    command = ['ssh', '-N', '-T', '-o', 'BatchMode=yes', '-o', 'ExitOnForwardFailure=yes',
               '-o', 'ConnectTimeout=10', '-o', 'ServerAliveInterval=10', '-o', 'ServerAliveCountMax=3',
               '-o', 'Hostname=' + address, '-o', 'HostKeyAlias=192.168.55.1',
               '-o', 'HostKeyAlgorithms=ssh-ed25519', '-o', 'StrictHostKeyChecking=yes',
               '-L', '127.0.0.1:8081:127.0.0.1:8080',
               '-R', '127.0.0.1:8770:127.0.0.1:8770', settings.get('ssh_alias', 'siteguard-jetson')]
    process = None
    opened = False
    imported = False

    def status(state):
        temporary = status_path.with_suffix('.tmp')
        temporary.write_text(json.dumps({'state': state, 'jetson_wifi_ip': address,
                                         'dashboard': url, 'received_events': store.count(),
                                         'ssh_pid': process.pid if process else None,
                                         'receiver_pid': __import__('os').getpid()}, indent=2), encoding='utf-8')
        temporary.replace(status_path)

    print('Jetson Wi-Fi: {} | Dashboard: {}'.format(address, url), flush=True)
    print('Received events: {}'.format(directory), flush=True)
    log = (config_path.parent / 'wireless-ssh.log').open('a', encoding='utf-8')
    try:
        while True:
            status('connecting')
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                       creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            while process.poll() is None:
                try:
                    with urlopen(url + 'api/status', timeout=3) as response:
                        json.load(response)
                    status('connected')
                    if not imported:
                        read_command = ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10',
                                        '-o', 'Hostname=' + address, '-o', 'HostKeyAlias=192.168.55.1',
                                        '-o', 'HostKeyAlgorithms=ssh-ed25519', '-o', 'StrictHostKeyChecking=yes',
                                        settings.get('ssh_alias', 'siteguard-jetson'),
                                        'cd /home/kihyeon/Site_Guard && .venv-jetson/bin/python tools/export_events.py']
                        result = subprocess.run(read_command, stdout=subprocess.PIPE, stderr=log,
                                                timeout=45, universal_newlines=True,
                                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                        if result.returncode == 0:
                            added = sum(store.receive(json.loads(line)) for line in result.stdout.splitlines() if line)
                            print('Imported {} existing events.'.format(added), flush=True)
                            imported = True
                            status('connected')
                    if not opened:
                        print('Wireless dashboard and event tunnel connected.', flush=True)
                        if not args.no_browser:
                            webbrowser.open(url)
                        opened = True
                except (OSError, ValueError, subprocess.TimeoutExpired):
                    status('connecting')
                time.sleep(2)
            status('reconnecting')
            print('Wi-Fi SSH connection closed; retrying in 5 seconds.', flush=True)
            time.sleep(5)
    except KeyboardInterrupt:
        pass
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
        receiver.shutdown()
        thread.join(timeout=5)
        receiver.server_close()
        status('stopped')
        store.close()
        log.close()


if __name__ == '__main__':
    main()
