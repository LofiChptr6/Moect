"""Expose Moect's local read endpoints to an MCP client over stdio."""
import argparse
import json
import os
import re
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from mcp.server.fastmcp import FastMCP


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def make_server(connection_file, port=None):
    server = FastMCP('Moect')
    opener = build_opener(ProxyHandler({}), NoRedirect())

    def get(path, params=None):
        try:
            connection = json.loads(connection_file.read_text(encoding='utf-8-sig'))
            url = urlsplit(connection['url'])
            token = connection['token']
            if (url.scheme != 'http' or url.hostname != '127.0.0.1' or url.port is None
                    or url.username or url.password or url.path or url.query or url.fragment
                    or not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', token)):
                raise ValueError
            endpoint = f'http://127.0.0.1:{port or url.port}{path}'
            if params:
                endpoint += '?' + urlencode(params)
            request = Request(endpoint, headers={'Authorization': 'Bearer ' + token})
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            raise RuntimeError('Cannot read a valid local Moect connection file. Start Moect with the API enabled.') from None
        try:
            with opener.open(request, timeout=15) as response:
                return json.load(response)
        except HTTPError as error:
            messages = {
                400: 'Moect could not read the requested conversation or filters.',
                401: 'Connection token expired. Reload the current Moect connection file.',
                409: 'Snapshot changed. Start the message query again without a cursor.',
            }
            raise RuntimeError(messages.get(error.code, f'Moect returned HTTP {error.code}.')) from None
        except (OSError, URLError, ValueError):
            raise RuntimeError('Moect is unavailable. Check the app and the SSH tunnel if used.') from None

    @server.tool()
    def moect_status() -> dict:
        """Check the running Moect API and its current snapshot status."""
        return get('/v1/status')

    @server.tool()
    def moect_sessions() -> dict:
        """List conversations and their IDs in the connected Moect snapshot."""
        return get('/v1/sessions')

    @server.tool()
    def moect_messages(session: str, query: str = '', limit: int = 30,
                       start: int | None = None, end: int | None = None,
                       before: dict | None = None) -> dict:
        """Read one conversation. Times are Unix seconds. Pass the returned cursor as before for older rows."""
        if not 1 <= limit <= 200:
            raise ValueError('Limit must be between 1 and 200.')
        params = {'session': session, 'query': query, 'limit': limit}
        if start is not None:
            params['start'] = start
        if end is not None:
            params['end'] = end
        if before is not None:
            params['before'] = json.dumps(before)
        return get('/v1/messages', params)

    return server


def main():
    local_app_data = os.environ.get('LOCALAPPDATA')
    default_file = (Path(local_app_data) / 'Moect/live-api.json' if local_app_data
                    else Path.home() / '.config/moect/live-api.json')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--connection', type=Path, default=default_file.expanduser())
    parser.add_argument('--port', type=int, help='Override the local port for an SSH tunnel')
    args = parser.parse_args()
    if args.port is not None and not 1 <= args.port <= 65535:
        parser.error('--port must be between 1 and 65535')
    make_server(args.connection, args.port).run(transport='stdio')


if __name__ == '__main__':
    main()
