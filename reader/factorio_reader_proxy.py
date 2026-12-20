#!/usr/bin/env python3
# Read-only reverse proxy for the test-instance Factorio memory reader.
# Only GET/HEAD are accepted; write-capable methods are rejected before reaching the reader.
import http.client
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

BACKEND_HOST = os.environ.get('READER_HOST', '127.0.0.1')
BACKEND_PORT = int(os.environ.get('READER_PORT', '34300'))
LISTEN_HOST = os.environ.get('PROXY_LISTEN_HOST', '0.0.0.0')
LISTEN_PORT = int(os.environ.get('PROXY_LISTEN_PORT', '34301'))
TIMEOUT = 180.0
ALLOWED_PATHS = {
    '/health', '/entity', '/status', '/inventory', '/fluid', '/belt',
    '/research', '/players', '/entities', '/handlers', '/index', '/batch',
    '/terrain', '/tile', '/all_entities', '/totals', '/ores', '/power',
}
HOP_BY_HOP = {
    'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
    'te', 'trailers', 'transfer-encoding', 'upgrade', 'content-length',
    'server', 'date',
}


class ReadOnlyProxy(BaseHTTPRequestHandler):
    server_version = 'factorio-reader-readonly/1.0'

    def log_message(self, fmt, *args):
        sys.stderr.write('%s %s\n' % (self.address_string(), fmt % args))
        sys.stderr.flush()

    def _json(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Proxy', 'factorio-reader-readonly')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def _reject_method(self):
        self._json(405, {'ok': False, 'error': 'read-only proxy: method not allowed',
                         'allowed': ['GET', 'HEAD']})

    def do_POST(self):
        self._reject_method()

    def do_PUT(self):
        self._reject_method()

    def do_PATCH(self):
        self._reject_method()

    def do_DELETE(self):
        self._reject_method()

    def do_OPTIONS(self):
        self._reject_method()

    def do_TRACE(self):
        self._reject_method()

    def do_CONNECT(self):
        self._reject_method()

    def _forward(self, head_only=False):
        parts = urlsplit(self.path)
        if parts.path not in ALLOWED_PATHS:
            self._json(404, {'ok': False, 'error': 'not a reader API path',
                             'path': parts.path})
            return
        try:
            conn = http.client.HTTPConnection(BACKEND_HOST, BACKEND_PORT, timeout=TIMEOUT)
            conn.request(self.command, self.path, headers={'Accept': self.headers.get('Accept', '*/*')})
            resp = conn.getresponse()
            data = resp.read()
            headers = [(k, v) for k, v in resp.getheaders() if k.lower() not in HOP_BY_HOP]
            conn.close()
        except Exception as ex:
            self._json(502, {'ok': False, 'error': 'reader backend unavailable',
                             'detail': type(ex).__name__})
            return
        self.send_response(resp.status)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Proxy', 'factorio-reader-readonly')
        self.end_headers()
        if not head_only:
            self.wfile.write(data)

    def do_GET(self):
        self._forward(False)

    def do_HEAD(self):
        self._forward(True)


def main():
    httpd = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), ReadOnlyProxy)
    httpd.daemon_threads = True
    sys.stderr.write('read-only proxy listening on %s:%d -> %s:%d\n' %
                     (LISTEN_HOST, LISTEN_PORT, BACKEND_HOST, BACKEND_PORT))
    sys.stderr.flush()
    httpd.serve_forever()


if __name__ == '__main__':
    main()