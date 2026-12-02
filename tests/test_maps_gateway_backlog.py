import os
import socket
import unittest
from contextlib import ExitStack
from unittest.mock import patch


class MapsGatewayBacklogTests(unittest.TestCase):
    def test_gateway_accepts_hundred_connections_before_dispatch(self):
        with patch.dict(os.environ, {'DATABASE_URL': 'postgresql://unused/unused'}):
            from realtime import google_gateway
        server_class = getattr(google_gateway, 'GatewayHTTPServer', google_gateway.ThreadingHTTPServer)
        with ExitStack() as resources:
            server = resources.enter_context(server_class(('127.0.0.1', 0), google_gateway.Handler))
            self.assertGreaterEqual(server.request_queue_size, 100)
            for number in range(100):
                connection = resources.enter_context(socket.create_connection(server.server_address, timeout=1))
                self.assertIsNotNone(connection)

    def test_gateway_serve_uses_configured_server(self):
        with patch.dict(os.environ, {'DATABASE_URL': 'postgresql://unused/unused'}):
            from realtime import google_gateway
        with patch.object(google_gateway, 'build'), patch.object(google_gateway, 'GatewayHTTPServer') as factory:
            google_gateway.serve()
        factory.return_value.serve_forever.assert_called_once()
        factory.return_value.server_close.assert_called_once()
