import json
import os
import socket
import tempfile
from unittest.mock import patch, MagicMock

import pytest

from app import (
    MLLP_START_BLOCK,
    MLLP_END_BLOCK,
    load_config,
    save_config,
    send_hl7_message,
    MLLPClient,
    parse_ack_status,
    split_hl7_messages,
    with_message_control_id,
    build_fake_ack,
)

# -- Sample HL7 messages used across tests --

SAMPLE_MSH = (
    "MSH|^~\\&|SendingApp|SendingFac|RecvApp|RecvFac|20250101120000||ADT^A01|12345|P|2.3"
)
SAMPLE_MESSAGE = f"{SAMPLE_MSH}\rPID|1||12345^^^MRN||Doe^John"
SAMPLE_ACK = "MSH|^~\\&|RecvApp|RecvFac|SendingApp|SendingFac|20250101120001||ACK^A01|99999|P|2.3\rMSA|AA|12345\r"


# ============================================================
# parse_ack_status
# ============================================================

class TestParseAckStatus:
    def test_aa_status(self):
        ack = "MSH|^~\\&|A|B|C|D|20250101||ACK|1|P|2.3\rMSA|AA|12345\r"
        assert parse_ack_status(ack) == "AA"

    def test_ae_status(self):
        ack = "MSH|^~\\&|A|B|C|D|20250101||ACK|1|P|2.3\rMSA|AE|12345\r"
        assert parse_ack_status(ack) == "AE"

    def test_ar_status(self):
        ack = "MSH|^~\\&|A|B|C|D|20250101||ACK|1|P|2.3\rMSA|AR|12345\r"
        assert parse_ack_status(ack) == "AR"

    def test_no_msa_returns_unknown(self):
        assert parse_ack_status("MSH|^~\\&|A|B\r") == "UNKNOWN"

    def test_empty_string_returns_unknown(self):
        assert parse_ack_status("") == "UNKNOWN"

    def test_msa_with_no_fields_returns_unknown(self):
        assert parse_ack_status("MSA") == "UNKNOWN"


# ============================================================
# split_hl7_messages
# ============================================================

class TestSplitHl7Messages:
    def test_single_message(self):
        msgs = split_hl7_messages("MSH|^~\\&|A\nPID|1||123")
        assert len(msgs) == 1
        assert msgs[0] == "MSH|^~\\&|A\rPID|1||123"

    def test_two_messages(self):
        raw = "MSH|^~\\&|A\nPID|1\nMSH|^~\\&|B\nPID|2"
        msgs = split_hl7_messages(raw)
        assert len(msgs) == 2
        assert msgs[0] == "MSH|^~\\&|A\rPID|1"
        assert msgs[1] == "MSH|^~\\&|B\rPID|2"

    def test_blank_lines_ignored(self):
        raw = "MSH|^~\\&|A\n\n\nPID|1\n\n"
        msgs = split_hl7_messages(raw)
        assert len(msgs) == 1
        assert "PID|1" in msgs[0]

    def test_no_msh_fallback(self):
        raw = "some random text"
        msgs = split_hl7_messages(raw)
        assert len(msgs) == 1
        assert msgs[0] == "some random text"

    def test_empty_input(self):
        assert split_hl7_messages("") == []
        assert split_hl7_messages("   ") == []

    def test_three_messages(self):
        raw = "MSH|A\nPID|1\nMSH|B\nPV1|2\nMSH|C\nOBX|3"
        msgs = split_hl7_messages(raw)
        assert len(msgs) == 3


# ============================================================
# with_message_control_id
# ============================================================

class TestWithMessageControlId:
    def test_sets_msh10(self):
        result = with_message_control_id(SAMPLE_MESSAGE, "NEW_ID")
        segments = result.split("\r")
        msh_fields = segments[0].split("|")
        assert msh_fields[9] == "NEW_ID"

    def test_preserves_other_fields(self):
        result = with_message_control_id(SAMPLE_MESSAGE, "NEW_ID")
        segments = result.split("\r")
        msh_fields = segments[0].split("|")
        assert msh_fields[2] == "SendingApp"
        assert msh_fields[3] == "SendingFac"
        assert "PID|1||12345^^^MRN||Doe^John" in result

    def test_pads_short_msh(self):
        short_msh = "MSH|^~\\&|App"
        result = with_message_control_id(short_msh, "PADDED_ID")
        fields = result.split("|")
        assert fields[9] == "PADDED_ID"

    def test_no_msh_returns_unchanged(self):
        msg = "PID|1||123"
        assert with_message_control_id(msg, "ID") == msg

    def test_replaces_existing_msh10(self):
        result = with_message_control_id(SAMPLE_MESSAGE, "REPLACED")
        msh_fields = result.split("\r")[0].split("|")
        assert msh_fields[9] == "REPLACED"


# ============================================================
# build_fake_ack
# ============================================================

class TestBuildFakeAck:
    def test_returns_aa_status(self):
        ack = build_fake_ack(SAMPLE_MESSAGE, "CTRL_ID")
        assert parse_ack_status(ack) == "AA"

    def test_contains_msa_segment(self):
        ack = build_fake_ack(SAMPLE_MESSAGE, "CTRL_ID")
        assert "\rMSA|" in ack

    def test_uses_provided_message_id(self):
        ack = build_fake_ack(SAMPLE_MESSAGE, "MY_CTRL")
        msa_line = [s for s in ack.split("\r") if s.startswith("MSA")][0]
        assert "MY_CTRL" in msa_line

    def test_swaps_sending_and_receiving(self):
        ack = build_fake_ack(SAMPLE_MESSAGE, None)
        msh_fields = ack.split("\r")[0].split("|")
        # Receiving app/fac from original becomes sending in ACK
        assert msh_fields[2] == "RecvApp"
        assert msh_fields[3] == "RecvFac"
        assert msh_fields[4] == "SendingApp"
        assert msh_fields[5] == "SendingFac"

    def test_ack_message_type(self):
        ack = build_fake_ack(SAMPLE_MESSAGE, None)
        msh_fields = ack.split("\r")[0].split("|")
        assert msh_fields[8] == "ACK^A01"

    def test_no_msh_defaults(self):
        ack = build_fake_ack("PID|1||123", None)
        assert parse_ack_status(ack) == "AA"
        assert ack.startswith("MSH|")

    def test_none_message_id_uses_original_msh10(self):
        ack = build_fake_ack(SAMPLE_MESSAGE, None)
        msa_line = [s for s in ack.split("\r") if s.startswith("MSA")][0]
        assert "12345" in msa_line


# ============================================================
# send_hl7_message (mocked socket)
# ============================================================

class TestSendHl7Message:
    def test_successful_send_and_receive(self):
        ack_bytes = MLLP_START_BLOCK + SAMPLE_ACK.encode() + MLLP_END_BLOCK
        mock_sock = MagicMock()
        mock_sock.recv.side_effect = [ack_bytes, b'']

        with patch("app.socket.create_connection") as mock_conn:
            mock_conn.return_value.__enter__ = MagicMock(return_value=mock_sock)
            mock_conn.return_value.__exit__ = MagicMock(return_value=False)
            result = send_hl7_message("MSH|test", "localhost", 2575)

        assert "MSA|AA" in result
        mock_sock.sendall.assert_called_once()
        sent = mock_sock.sendall.call_args[0][0]
        assert sent.startswith(MLLP_START_BLOCK)
        assert sent.endswith(MLLP_END_BLOCK)

    def test_connection_error_returns_error_string(self):
        with patch("app.socket.create_connection", side_effect=ConnectionRefusedError("refused")):
            result = send_hl7_message("MSH|test", "localhost", 9999)
        assert result.startswith("Error:")

    def test_timeout_returns_error_string(self):
        with patch("app.socket.create_connection", side_effect=socket.timeout("timed out")):
            result = send_hl7_message("MSH|test", "localhost", 2575, timeout=1)
        assert result.startswith("Error:")

    def test_mllp_framing(self):
        mock_sock = MagicMock()
        mock_sock.recv.side_effect = [MLLP_START_BLOCK + b"ACK" + MLLP_END_BLOCK]

        with patch("app.socket.create_connection") as mock_conn:
            mock_conn.return_value.__enter__ = MagicMock(return_value=mock_sock)
            mock_conn.return_value.__exit__ = MagicMock(return_value=False)
            send_hl7_message("HELLO", "localhost", 2575)

        sent = mock_sock.sendall.call_args[0][0]
        assert sent == b'\x0bHELLO\x1c\r'


# ============================================================
# load_config / save_config
# ============================================================

class TestConfig:
    def test_save_and_load_roundtrip(self, tmp_path):
        config_file = tmp_path / "config.json"
        with patch("app.CONFIG_PATH", str(config_file)):
            save_config("myhost", 1234)
            host, port = load_config()
        assert host == "myhost"
        assert port == 1234

    def test_load_defaults_when_missing(self, tmp_path):
        config_file = tmp_path / "nonexistent.json"
        with patch("app.CONFIG_PATH", str(config_file)):
            host, port = load_config()
        assert host == "host.docker.internal"
        assert port == 2575

    def test_save_overwrites(self, tmp_path):
        config_file = tmp_path / "config.json"
        with patch("app.CONFIG_PATH", str(config_file)):
            save_config("first", 1111)
            save_config("second", 2222)
            host, port = load_config()
        assert host == "second"
        assert port == 2222


# ============================================================
# SSL support
# ============================================================

class TestSsl:
    def test_context_verifies_by_default(self):
        import ssl
        from app import build_ssl_context
        ctx = build_ssl_context()
        assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname

    def test_context_ignore_cert(self):
        import ssl
        from app import build_ssl_context
        ctx = build_ssl_context(ignore_cert=True)
        assert ctx.verify_mode == ssl.CERT_NONE and not ctx.check_hostname

    def test_send_wraps_socket_when_ssl(self):
        tls_sock = MagicMock()
        tls_sock.recv.side_effect = [MLLP_START_BLOCK + b"ACK" + MLLP_END_BLOCK]
        ctx = MagicMock()
        ctx.wrap_socket.return_value.__enter__.return_value = tls_sock
        with patch("app.socket.create_connection"), patch("app.build_ssl_context", return_value=ctx) as b:
            result = send_hl7_message("HELLO", "localhost", 2575, use_ssl=True, ignore_cert=True)
        b.assert_called_once_with(True)
        assert ctx.wrap_socket.call_args.kwargs["server_hostname"] == "localhost"
        tls_sock.sendall.assert_called_once_with(b'\x0bHELLO\x1c\r')
        assert result == "ACK"

    def test_real_tls_roundtrip_self_signed(self, tmp_path):
        import ssl, subprocess, threading
        cert, key = tmp_path / "c.pem", tmp_path / "k.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key),
                        "-out", str(cert), "-days", "1", "-subj", "/CN=localhost"],
                       check=True, capture_output=True)
        sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        sctx.load_cert_chain(str(cert), str(key))
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0)); srv.listen(1)
        port = srv.getsockname()[1]

        def serve():
            conn, _ = srv.accept()
            with sctx.wrap_socket(conn, server_side=True) as t:
                t.recv(4096)
                t.sendall(MLLP_START_BLOCK + b"MSA|AA|1" + MLLP_END_BLOCK)
        th = threading.Thread(target=serve, daemon=True); th.start()
        ok = send_hl7_message("MSH|x", "127.0.0.1", port, timeout=5, use_ssl=True, ignore_cert=True)
        th.join(5); srv.close()
        assert ok == "MSA|AA|1"

        # Without ignore_cert the self-signed cert must be rejected
        srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(1)
        port = srv.getsockname()[1]
        th = threading.Thread(target=lambda: (lambda c: c.close())(srv.accept()[0]), daemon=True)
        def serve2():
            conn, _ = srv.accept()
            try:
                sctx.wrap_socket(conn, server_side=True)
            except Exception:
                pass
        th = threading.Thread(target=serve2, daemon=True); th.start()
        bad = send_hl7_message("MSH|x", "127.0.0.1", port, timeout=5, use_ssl=True)
        srv.close()
        assert bad.startswith("Error:")


# ============================================================
# MLLPClient (persistent connection + retries)
# ============================================================

def _ack_server(drop_after=None):
    """Plain MLLP server. Replies AA to each message. If drop_after is set, closes
    each connection after that many messages (simulating a firewall idle drop)
    WITHOUT acking the next one. Returns (port, stats, stop)."""
    import threading
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0)); srv.listen(5)
    stats = {"accepts": 0, "messages": 0}

    def handle(conn):
        served = 0
        buf = b''
        with conn:
            while True:
                try:
                    chunk = conn.recv(4096)
                except OSError:
                    return
                if not chunk:
                    return
                buf += chunk
                while MLLP_END_BLOCK in buf:
                    _, _, buf = buf.partition(MLLP_END_BLOCK)
                    if drop_after is not None and served >= drop_after:
                        return  # close without ACK
                    served += 1
                    stats["messages"] += 1
                    conn.sendall(MLLP_START_BLOCK + b"MSH|x\rMSA|AA|1\r" + MLLP_END_BLOCK)

    def loop():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            stats["accepts"] += 1
            threading.Thread(target=handle, args=(conn,), daemon=True).start()

    threading.Thread(target=loop, daemon=True).start()
    return srv.getsockname()[1], stats, srv.close


class TestMLLPClient:
    def test_reuses_one_connection(self):
        port, stats, stop = _ack_server()
        with MLLPClient("127.0.0.1", port, timeout=3) as c:
            acks = [c.send(f"MSH|{i}") for i in range(5)]
        stop()
        assert all("MSA|AA" in a for a in acks)
        assert stats["accepts"] == 1 and c.connects == 1 and c.retries == 0

    def test_reconnects_after_server_drops_connection(self):
        port, stats, stop = _ack_server(drop_after=1)
        with MLLPClient("127.0.0.1", port, timeout=3, backoff=0, sleep=lambda s: None) as c:
            acks = [c.send(f"MSH|{i}") for i in range(4)]
        stop()
        assert all("MSA|AA" in a for a in acks)
        assert c.retries >= 1 and stats["accepts"] > 1

    def test_gives_up_after_max_retries(self):
        sleeps = []
        c = MLLPClient("127.0.0.1", 1, timeout=1, max_retries=2, backoff=0.5, sleep=sleeps.append)
        result = c.send("MSH|x")
        assert result.startswith("Error:") and "3 attempt(s)" in result
        assert sleeps == [0.5, 1.0]

    def test_no_retries_when_zero(self):
        sleeps = []
        c = MLLPClient("127.0.0.1", 1, timeout=1, max_retries=0, sleep=sleeps.append)
        assert c.send("MSH|x").startswith("Error:") and sleeps == []

    def test_backoff_is_capped(self):
        sleeps = []
        c = MLLPClient("127.0.0.1", 1, timeout=1, max_retries=5, backoff=1, max_backoff=3, sleep=sleeps.append)
        c.send("MSH|x")
        assert sleeps == [1, 2, 3, 3, 3]

    def test_cert_failure_not_retried(self):
        import ssl as _ssl
        sleeps = []
        c = MLLPClient("127.0.0.1", 1, max_retries=3, sleep=sleeps.append)
        with patch.object(c, "connect", side_effect=_ssl.SSLCertVerificationError("bad cert")):
            result = c.send("MSH|x")
        assert result.startswith("Error:") and sleeps == [] and "1 attempt(s)" in result

    def test_closed_before_ack_is_error(self):
        port, stats, stop = _ack_server(drop_after=0)
        c = MLLPClient("127.0.0.1", port, timeout=3, max_retries=1, backoff=0, sleep=lambda s: None)
        result = c.send("MSH|x")
        stop()
        assert result.startswith("Error:") and "closed before ACK" in result
