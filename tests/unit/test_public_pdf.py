import socket
import unittest
from unittest.mock import MagicMock, patch

from pauk.sources.public_pdf import _public_socket, download_public_pdf


class PublicPdfDownloadTest(unittest.TestCase):
    @patch("pauk.sources.public_pdf.socket.socket")
    @patch("pauk.sources.public_pdf.socket.getaddrinfo")
    def test_pins_resolved_address_and_rejects_mixed_answers(self, resolve, create_socket):
        public = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))
        resolve.return_value = [public]
        self.assertIs(_public_socket("publisher.org", 443, 5), create_socket.return_value)
        create_socket.return_value.connect.assert_called_once_with(public[-1])
        create_socket.reset_mock()
        resolve.return_value = [public, (*public[:-1], ("127.0.0.1", 443))]
        with self.assertRaisesRegex(ValueError, "non-public"):
            _public_socket("publisher.org", 443, 5)
        create_socket.assert_not_called()

    @patch("pauk.sources.public_pdf.ssl.create_default_context")
    @patch("pauk.sources.public_pdf.HTTPConnection")
    @patch("pauk.sources.public_pdf._public_socket")
    def test_redirect_validates_new_destination_before_sending(self, connect, http, tls):
        response = MagicMock(status=302)
        response.getheader.return_value = "https://cdn.publisher.org/paper.pdf"
        http.return_value.getresponse.return_value.__enter__.return_value = response
        connect.side_effect = [MagicMock(), ValueError("non-public")]
        with self.assertRaisesRegex(ValueError, "non-public"):
            download_public_pdf("https://publisher.org/article", 5)
        self.assertEqual([call.args for call in connect.call_args_list],
                         [("publisher.org", 443, 5), ("cdn.publisher.org", 443, 5)])
        self.assertEqual(tls.return_value.wrap_socket.call_args.kwargs["server_hostname"], "publisher.org")
        http.return_value.request.assert_called_once()

    @patch("pauk.sources.public_pdf.HTTPConnection")
    @patch("pauk.sources.public_pdf._public_socket")
    def test_returns_bytes_and_enforces_size_limit(self, connect, http):
        response = MagicMock(status=200)
        http.return_value.getresponse.return_value.__enter__.return_value = response
        with patch("pauk.sources.public_pdf._MAX_BYTES", 4):
            response.read.return_value = b"%PDF"
            self.assertEqual(download_public_pdf("http://publisher.org/é%20x?q=é", 5), b"%PDF")
            target = http.return_value.request.call_args.args[1]
            self.assertEqual(target, "/%C3%A9%20x?q=%C3%A9")
            response.read.return_value = b"%PDF-"
            with self.assertRaisesRegex(ValueError, "size limit"):
                download_public_pdf("http://publisher.org/paper", 5)
        response.read.assert_called_with(5)
