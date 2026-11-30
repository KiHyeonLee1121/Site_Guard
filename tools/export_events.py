"""Export the complete local event history as JSONL without changing the database."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from siteguard.config import load
from siteguard.storage.database import Database


def export_events(path):
    uri = Path(path).resolve().as_uri() + '?mode=ro'
    connection = sqlite3.connect(uri, uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    try:
        for row in connection.execute('SELECT * FROM events ORDER BY created,rowid'):
            yield Database.unpack(row)
    finally:
        connection.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', default='config/edge-server.yaml')
    parser.add_argument('--database')
    args = parser.parse_args()
    database = args.database or load(args.config)['storage']['database']
    for event in export_events(database):
        print(json.dumps(event, ensure_ascii=True))


if __name__ == '__main__':
    main()
