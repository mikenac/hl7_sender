import streamlit as st
import socket
import ssl
import json
import os
import time
import math
import pandas as pd
import uuid

MLLP_START_BLOCK = b'\x0b'
MLLP_END_BLOCK = b'\x1c\r'

CONFIG_PATH = os.path.join(os.path.dirname(__file__), 'config.json')

def load_config():
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, 'r') as f:
            config = json.load(f)
        return config.get('HOST', 'host.docker.internal'), config.get('PORT', 2575)
    return 'host.docker.internal', 2575

def save_config(host, port):
    with open(CONFIG_PATH, 'w') as f:
        json.dump({'HOST': host, 'PORT': port}, f, indent=2)

def build_ssl_context(ignore_cert: bool = False):
    """Create a client SSL context; optionally skip certificate/hostname verification."""
    context = ssl.create_default_context()
    if ignore_cert:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context

def send_hl7_message(message: str, host: str, port: int, timeout=10,
                     use_ssl: bool = False, ignore_cert: bool = False):
    """Send HL7 message via MLLP (optionally over TLS) and receive ACK."""
    mllp_message = MLLP_START_BLOCK + message.encode() + MLLP_END_BLOCK

    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            if use_ssl:
                context = build_ssl_context(ignore_cert)
                with context.wrap_socket(sock, server_hostname=host) as tls_sock:
                    return _exchange(tls_sock, mllp_message)
            return _exchange(sock, mllp_message)
    except Exception as e:
        return f"Error: {e}"

class MLLPClient:
    """MLLP client that keeps one connection open across sends.

    Reconnects and retries (exponential backoff) when the connection has been
    dropped, e.g. by a firewall idle timeout, or the peer closes before ACKing.
    A retried message is resent unchanged, so it keeps the same MSH-10.
    """

    def __init__(self, host, port, timeout=10, use_ssl=False, ignore_cert=False,
                 max_retries=3, backoff=0.5, max_backoff=5.0, sleep=time.sleep):
        self.host, self.port, self.timeout = host, port, timeout
        self.use_ssl, self.ignore_cert = use_ssl, ignore_cert
        self.max_retries, self.backoff, self.max_backoff = max_retries, backoff, max_backoff
        self._sleep = sleep
        self.sock = None
        self._buf = b''
        self.connects = 0
        self.retries = 0

    def connect(self):
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            if self.use_ssl:
                sock = build_ssl_context(self.ignore_cert).wrap_socket(sock, server_hostname=self.host)
        except Exception:
            sock.close()
            raise
        self.sock = sock
        self._buf = b''
        self.connects += 1

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None
        self._buf = b''

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def _recv_ack(self):
        while MLLP_END_BLOCK not in self._buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("connection closed before ACK was received")
            self._buf += chunk
        data, _, self._buf = self._buf.partition(MLLP_END_BLOCK)
        return data.lstrip(MLLP_START_BLOCK).decode(errors="replace")

    def send(self, message: str):
        """Send one message and return the ACK, or a string starting with 'Error:'."""
        payload = MLLP_START_BLOCK + message.encode() + MLLP_END_BLOCK
        last_error = None
        for attempt in range(self.max_retries + 1):
            try:
                if self.sock is None:
                    self.connect()
                self.sock.sendall(payload)
                return self._recv_ack()
            except Exception as e:
                last_error = e
                self.close()
                # Retrying can't fix an untrusted certificate.
                if isinstance(e, ssl.SSLCertVerificationError) or attempt >= self.max_retries:
                    break
                self.retries += 1
                self._sleep(min(self.backoff * (2 ** attempt), self.max_backoff))
        return f"Error: {last_error} (after {attempt + 1} attempt(s))"

def _exchange(sock, mllp_message: bytes):
    sock.sendall(mllp_message)
    ack_data = b''
    while True:
        chunk = sock.recv(1024)
        if not chunk:
            break
        ack_data += chunk
        if MLLP_END_BLOCK in chunk:
            break
    return ack_data.strip(MLLP_START_BLOCK + MLLP_END_BLOCK).decode()

def parse_ack_status(ack_message: str):
    """Return ACK status (AA, AE, AR) if available."""
    for line in ack_message.strip().split("\r"):
        if line.startswith("MSA"):
            fields = line.split("|")
            return fields[1] if len(fields) > 1 else "UNKNOWN"
    return "UNKNOWN"

def split_hl7_messages(raw_input: str):
    """
    Split pasted HL7 text into individual messages using lines that start with MSH as boundaries.
    Falls back to one message if no MSH is found.
    """
    lines = [line.strip() for line in raw_input.splitlines() if line.strip()]
    messages = []
    current = []

    for line in lines:
        if line.startswith("MSH"):
            if current:
                messages.append("\r".join(current))
                current = []
        current.append(line)

    if current:
        messages.append("\r".join(current))

    if not messages and raw_input.strip():
        messages.append(raw_input.strip())

    return messages

def with_message_control_id(message: str, message_id: str):
    """Return message with MSH-10 set to message_id when MSH is present."""
    segments = message.split("\r")
    for idx, segment in enumerate(segments):
        if segment.startswith("MSH") and len(segment) >= 4:
            field_sep = segment[3]
            fields = segment.split(field_sep)
            while len(fields) <= 9:
                fields.append("")
            fields[9] = message_id
            segments[idx] = field_sep.join(fields)
            return "\r".join(segments)
    return message

def build_fake_ack(message: str, message_id: str | None):
    """Build a minimal AA ACK using the inbound MSH fields when available."""
    ack_time = time.strftime("%Y%m%d%H%M%S")
    segments = message.split("\r")
    msh = next((s for s in segments if s.startswith("MSH")), "")
    if msh:
        field_sep = msh[3]
        fields = msh.split(field_sep)
        encoding_chars = fields[1] if len(fields) > 1 and fields[1] else "^~\\&"
        comp_sep = encoding_chars[0] if encoding_chars else "^"
        sending_app = fields[2] if len(fields) > 2 else ""
        sending_fac = fields[3] if len(fields) > 3 else ""
        recv_app = fields[4] if len(fields) > 4 else ""
        recv_fac = fields[5] if len(fields) > 5 else ""
        msg_type = fields[8] if len(fields) > 8 else ""
        processing_id = fields[11] if len(fields) > 11 else "P"
        version_id = fields[12] if len(fields) > 12 else "2.3"
        msg_type_comps = msg_type.split(comp_sep) if msg_type else []
        ack_msg_type = comp_sep.join(["ACK"] + msg_type_comps[1:]) if msg_type_comps else "ACK"
    else:
        field_sep = "|"
        encoding_chars = "^~\\&"
        comp_sep = "^"
        sending_app = ""
        sending_fac = ""
        recv_app = ""
        recv_fac = ""
        processing_id = "P"
        version_id = "2.3"
        ack_msg_type = "ACK"
    ack_id = uuid.uuid4().hex
    control_id = message_id or (fields[9] if msh and len(fields) > 9 else "")
    return (
        f"MSH{field_sep}{encoding_chars}{field_sep}{recv_app}{field_sep}{recv_fac}"
        f"{field_sep}{sending_app}{field_sep}{sending_fac}{field_sep}{ack_time}"
        f"{field_sep}{field_sep}{ack_msg_type}{field_sep}{ack_id}{field_sep}{processing_id}"
        f"{field_sep}{version_id}\r"
        f"MSA{field_sep}AA{field_sep}{control_id}\r"
    )

def build_summary_rows(records, show_cycle):
    """Build summary table rows from ACK records."""
    rows = []
    for record in records:
        preview = record["ack"].replace("\r", "\\r")
        s = parse_ack_status(record["ack"])
        label = {"AA": "\u2705 AA (Accept)", "AE": "\u26a0\ufe0f AE (Error)",
                 "AR": "\u274c AR (Reject)"}.get(s, "\u26a0\ufe0f Unknown")
        row = {"Message": record["message_idx"], "Attempt": record["attempt"],
               "MSH-10": record["message_id"] or "", "Status": label,
               "ACK Preview": (preview[:120] + "\u2026") if len(preview) > 120 else preview}
        if show_cycle:
            row = {"Cycle": record["cycle"], **row}
        rows.append(row)
    return rows

# --- Streamlit UI ---
st.set_page_config(page_title="HL7 MLLP Test Sender", layout="wide")
st.title("\U0001F4E4 HL7 MLLP Test Sender")

if "metrics_history" not in st.session_state:
    st.session_state["metrics_history"] = []
if "send_results" not in st.session_state:
    st.session_state["send_results"] = None

default_host, default_port = load_config()
col1, col2, col3 = st.columns([1, 1, 1])
host = col1.text_input("Target Host", default_host)
port = col2.number_input("Target Port", value=int(default_port), step=1)
repeat_count = col3.number_input("Repeat Count", min_value=1, value=1, step=1,
                                  help="Number of times to send each message per cycle.")

scol1, scol2 = st.columns(2)
interval_minutes = scol1.number_input("Send Every (minutes)", min_value=0.0, value=0.0, step=0.5,
                                       help="Interval between send cycles. 0 = one-shot (no scheduling).")
duration_minutes = scol2.number_input("For Duration (minutes)", min_value=0.0, value=0.0, step=1.0,
                                       help="Total time to keep sending. 0 = one-shot.")

scheduled_mode = interval_minutes > 0 and duration_minutes > 0
if scheduled_mode:
    total_cycles = math.floor(duration_minutes / interval_minutes) + 1
    st.info(f"Will send every {interval_minutes} min for {duration_minutes} min — **{total_cycles} cycles** "
            f"({total_cycles * int(repeat_count)} total send(s) per message).")
generate_message_id = st.checkbox(
    "Generate unique message control ID (MSH-10) per send",
    value=True,
    help="When enabled, each send attempt gets a new MSH-10."
)
ssl_col1, ssl_col2 = st.columns(2)
use_ssl = ssl_col1.checkbox(
    "Use SSL/TLS",
    value=False,
    help="Wrap the MLLP connection in TLS."
)
ignore_cert = ssl_col2.checkbox(
    "Ignore certificate errors",
    value=False,
    disabled=not use_ssl,
    help="Skip certificate and hostname verification (e.g. self-signed certs). Only applies when SSL is enabled."
)
reuse_connection = st.checkbox(
    "Keep connection open between messages",
    value=True,
    help="Reuse one connection for the whole batch (faster, especially with SSL). "
         "If it is dropped, it reconnects and retries automatically."
)
max_retries = st.number_input("Max retries per message", min_value=0, value=3, step=1,
                              disabled=not reuse_connection,
                              help="Reconnect-and-resend attempts after a failed send, with exponential backoff.")
simulate_ack = st.checkbox(
    "Simulate ACK (no network send)",
    value=False,
    help="When enabled, returns a fake ACK without opening a socket."
)

if st.button("Save Host/Port as Default"):
    save_config(host, int(port))
    st.success(f"Saved default HOST={host}, PORT={int(port)}.")

hl7_input = st.text_area("HL7 Message", height=300, placeholder="Paste your HL7 message here...")
uploaded_file = st.file_uploader("Or upload HL7 text file", type=["txt", "hl7"], accept_multiple_files=False)

if st.button("Send HL7 Message"):
    file_content = ""
    if uploaded_file:
        file_content = uploaded_file.getvalue().decode("utf-8", errors="replace")

    input_source = file_content if file_content.strip() else hl7_input
    hl7_messages = split_hl7_messages(input_source)
    if not hl7_messages:
        st.warning("Please provide a valid HL7 message via text or file upload.")
    else:
        num_cycles = math.floor(duration_minutes / interval_minutes) + 1 if scheduled_mode else 1
        results = {
            "ack_records": [],
            "per_attempt_durations": [],
            "batch_start_time": time.perf_counter(),
            "batch_end_time": None,
            "num_cycles": num_cycles,
            "num_messages": len(hl7_messages),
            "repeat_count": int(repeat_count),
            "error_message": None,
            "cancelled": False,
        }
        st.session_state["send_results"] = results

        status_placeholder = st.empty()
        stop_placeholder = st.empty()
        client = MLLPClient(host, int(port), use_ssl=use_ssl, ignore_cert=ignore_cert,
                            max_retries=int(max_retries) if reuse_connection else 0)
        live_table_placeholder = st.empty() if scheduled_mode else None

        if scheduled_mode:
            stop_placeholder.button("Stop Sending", key="stop_btn", type="secondary")

        for cycle in range(1, num_cycles + 1):
            if scheduled_mode:
                status_placeholder.info(
                    f"Cycle {cycle}/{num_cycles} — "
                    f"sending {len(hl7_messages)} message(s) x {int(repeat_count)} repeat(s)..."
                )
            else:
                status_placeholder.info(f"Sending {len(hl7_messages)} message(s) x {int(repeat_count)} repeat(s)...")

            for msg_idx, message in enumerate(hl7_messages, start=1):
                for attempt in range(1, int(repeat_count) + 1):
                    attempt_start = time.perf_counter()
                    message_to_send = message
                    message_id = None
                    if generate_message_id:
                        message_id = uuid.uuid4().hex
                        message_to_send = with_message_control_id(message_to_send, message_id)
                    if simulate_ack:
                        ack = build_fake_ack(message_to_send, message_id)
                    else:
                        ack = client.send(message_to_send)
                        if not reuse_connection:
                            client.close()
                    attempt_duration = time.perf_counter() - attempt_start
                    if ack.startswith("Error:"):
                        results["error_message"] = f"Cycle {cycle}, Message {msg_idx}, Attempt {attempt}: {ack}"
                        break
                    results["ack_records"].append({
                        "cycle": cycle,
                        "message_idx": msg_idx,
                        "attempt": attempt,
                        "ack": ack,
                        "message_id": message_id,
                        "duration": attempt_duration
                    })
                    results["per_attempt_durations"].append(attempt_duration)
                if results["error_message"]:
                    break
            if results["error_message"]:
                break

            # Update live results table after each cycle
            if live_table_placeholder and results["ack_records"]:
                live_table_placeholder.dataframe(
                    build_summary_rows(results["ack_records"], show_cycle=True),
                    hide_index=True, use_container_width=True, height=240)

            # Wait for next cycle if not the last one
            if scheduled_mode and cycle < num_cycles:
                wait_seconds = interval_minutes * 60
                wait_end = time.perf_counter() + wait_seconds
                while time.perf_counter() < wait_end:
                    remaining = wait_end - time.perf_counter()
                    mins, secs = divmod(int(remaining), 60)
                    status_placeholder.info(
                        f"Cycle {cycle}/{num_cycles} complete — "
                        f"next send in {mins}:{secs:02d}"
                    )
                    time.sleep(min(1.0, remaining))

        client.close()
        results["connects"] = client.connects
        results["retries"] = client.retries
        status_placeholder.empty()
        stop_placeholder.empty()
        if live_table_placeholder:
            live_table_placeholder.empty()
        results["batch_end_time"] = time.perf_counter()

# --- Display results from session state ---
results = st.session_state.get("send_results")
if results and results["ack_records"]:
    ack_records = results["ack_records"]
    per_attempt_durations = results["per_attempt_durations"]
    num_cycles = results["num_cycles"]
    rpt = results["repeat_count"]
    batch_end = results["batch_end_time"] or time.perf_counter()
    cancelled = results["batch_end_time"] is None

    total_expected = results["num_messages"] * rpt * num_cycles
    attempts_info = f"Sent {len(ack_records)} message attempt(s) successfully."
    if cancelled:
        attempts_info += " Cancelled by user."
    elif total_expected > len(ack_records):
        attempts_info += " Stopped early due to an error."
    st.info(attempts_info)

    last_ack = ack_records[-1]["ack"]
    last_message_id = ack_records[-1]["message_id"]
    status = parse_ack_status(last_ack)
    if status == "AA":
        st.success("\u2705 ACK Status: AA (Application Accept)")
    elif status == "AE":
        st.error("\u274c ACK Status: AE (Application Error)")
    elif status == "AR":
        st.error("\u274c ACK Status: AR (Application Reject)")
    else:
        st.warning(f"\u26a0\ufe0f Unknown ACK status: {status}")
    if results.get("retries"):
        st.warning(f"Connection was re-established {results['retries']} time(s) during this run "
                   f"({results['connects']} connection(s) total).")
    if last_message_id:
        st.info(f"Last sent Message Control ID (MSH-10): {last_message_id}")

    header_suffix = " (Last Attempt)" if rpt > 1 or num_cycles > 1 else ""
    st.subheader(f"\U0001F4C4 Raw ACK Message{header_suffix}")
    st.code(last_ack, language="hl7")

    st.subheader(f"\U0001F4C4 Parsed ACK Segments{header_suffix}")
    segments = last_ack.strip().split("\r")
    for segment in segments:
        st.text(segment)

    if rpt > 1 or results["num_messages"] > 1 or num_cycles > 1:
        st.subheader("\U0001F4CA ACK Summary")
        summary_rows = build_summary_rows(ack_records, show_cycle=num_cycles > 1)
        had_failures = any(parse_ack_status(r["ack"]) != "AA" for r in ack_records)
        st.dataframe(summary_rows, hide_index=True, use_container_width=True, height=240)
        if had_failures:
            st.warning("Some ACKs indicate errors or rejects. Check the summary and raw ACK for details.")

    total_attempts = len(ack_records)
    total_elapsed = max(batch_end - results["batch_start_time"], 0)
    messages_per_sec = (total_attempts / total_elapsed) if total_elapsed > 0 else 0
    avg_time_ms = (sum(per_attempt_durations) / total_attempts * 1000) if total_attempts else 0

    st.subheader("\U0001F4C8 Metrics")
    mcol1, mcol2 = st.columns(2)
    mcol1.metric("Messages/sec", f"{messages_per_sec:.2f}")
    mcol2.metric("Avg send time (ms)", f"{avg_time_ms:.2f}")

    st.session_state["metrics_history"].append({
        "timestamp": time.strftime("%H:%M:%S"),
        "messages_per_sec": messages_per_sec,
        "avg_time_ms": avg_time_ms
    })
    history_df = pd.DataFrame(st.session_state["metrics_history"])
    if not history_df.empty:
        st.line_chart(history_df.set_index("timestamp"))

    if results["error_message"]:
        st.error(results["error_message"])
elif results and results["error_message"]:
    st.error(results["error_message"])
