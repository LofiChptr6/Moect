"""Print live message events from a running API-enabled Moect (stdlib only)."""
import argparse
import json
import os
from pathlib import Path
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--connection', type=Path,
                        default=Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'Moect/live-api.json')
    parser.add_argument('--last-event-id', help='Resume using a previously received event ID')
    args = parser.parse_args()
    connection = json.loads(args.connection.read_text(encoding='utf-8'))
    headers = {'Authorization': 'Bearer ' + connection['token']}
    if args.last_event_id:
        headers['Last-Event-ID'] = args.last_event_id
    request = Request(connection['url'] + '/v1/events', headers=headers)
    try:
        with urlopen(request, timeout=30) as response:
            for line in response:
                text = line.decode('utf-8').rstrip('\r\n')
                if text:
                    print(text, flush=True)
    except HTTPError as error:
        if error.code == 409:
            print('Replay expired. Fetch message history and reconnect without --last-event-id.', file=sys.stderr)
            return 2
        raise
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == '__main__':
    sys.exit(main())
