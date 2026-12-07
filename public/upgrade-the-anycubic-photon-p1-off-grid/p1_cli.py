#!/usr/bin/env python3
"""
Anycubic Photon P1 (modeId=131, deviceType=lcd) Local Network (LAN) CLI
Reverse-engineered from usr/local/bin/PhotonNet and usr/local/lib/libacamera.so.

Supported Protocols:
  1. SSDP Discovery (UDP multicast 239.255.255.250:1900, ST: ac:3dprinter:lcd)
  2. HTTP Info & Handshake API (Port 18910: GET /info, POST /ctrl with MD5 sign & AES-128-CBC)
  3. HTTP Model Upload API (Port 18910 & 50050: POST /upload/<filename>, POST /upload)
  4. Local MQTT over TLSv1.2 Broker API (Port 8883: all LAN command types & actions)
  5. Local HTTP-FLV Live Camera Stream (Port 18088: GET /live/0, GET /flv)
  6. One-shot Global Cloud OTA Check & Firmware Download (for offline USB updates)
"""

import argparse
import base64
import hashlib
import http.client
import json
import os
import random
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple


# ============================================================================
# 1. Crypto & Signing Helpers (Reverse-engineered from PhotonNet 0x22e04 & 0x23be4)
# ============================================================================

def compute_ctrl_signature(lan_token: str, ts: str, nonce: str) -> str:
    """
    Computes the `sign` query parameter required by POST /ctrl (PhotonNet 0x23be4):
      1. Take the first 16 chars of the 32-char lanToken: lan_token[:16]
      2. Compute lowercase MD5 hex string (32 chars): h1 = md5(lan_token[:16])
      3. Concatenate h1 + ts + nonce
      4. Compute lowercase MD5 hex string: sign = md5(h1 + ts + nonce)
    """
    if len(lan_token) < 16:
        raise ValueError(f"lanToken must be at least 16 characters (got {len(lan_token)})")
    prefix16 = lan_token[:16].encode("utf-8")
    h1 = hashlib.md5(prefix16).hexdigest().lower()
    combined = f"{h1}{ts}{nonce}".encode("utf-8")
    return hashlib.md5(combined).hexdigest().lower()


def decrypt_ctrl_info(b64_ciphertext: str, lan_token: str, iv_token: str) -> Dict[str, Any]:
    """
    Decrypts `data.info` from POST /ctrl using AES-128-CBC (PhotonNet 0x22e04):
      - Key: second 16 characters of lanToken (lan_token[16:32])
      - IV:  16-character `data.token` returned in the /ctrl JSON response
      - Padding: PKCS#7
    """
    if len(lan_token) < 32:
        raise ValueError(f"lanToken must be 32 characters for AES-128 key extraction (got {len(lan_token)})")
    if len(iv_token) != 16:
        raise ValueError(f"IV token must be 16 characters (got {len(iv_token)})")

    key = lan_token[16:32].encode("utf-8")
    iv = iv_token.encode("utf-8")
    ciphertext = base64.b64decode(b64_ciphertext)

    plaintext: Optional[bytes] = None

    # Method 1: cryptography package (if available)
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        from cryptography.hazmat.primitives import padding

        cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
        decryptor = cipher.decryptor()
        padded = decryptor.update(ciphertext) + decryptor.finalize()
        unpadder = padding.PKCS7(128).unpadder()
        plaintext = unpadder.update(padded) + unpadder.finalize()
    except ImportError:
        pass

    # Method 2: PyCryptodome (if available)
    if plaintext is None:
        try:
            from Crypto.Cipher import AES
            from Crypto.Util.Padding import unpad

            cipher = AES.new(key, AES.MODE_CBC, iv)
            plaintext = unpad(cipher.decrypt(ciphertext), AES.block_size)
        except ImportError:
            pass

    # Method 3: openssl CLI fallback
    if plaintext is None:
        proc = subprocess.run(
            [
                "openssl", "enc", "-d", "-aes-128-cbc",
                "-K", key.hex(),
                "-iv", iv.hex(),
            ],
            input=ciphertext,
            capture_output=True,
            check=True,
        )
        plaintext = proc.stdout

    # Strip any trailing null bytes if present and parse JSON
    text = plaintext.rstrip(b"\x00").decode("utf-8")
    return json.loads(text)


def encrypt_ctrl_info(payload: Dict[str, Any], lan_token: str, iv_token: str) -> str:
    """
    Encrypts a JSON payload using the same AES-128-CBC scheme as PhotonNet (used for self-testing).
    """
    key = lan_token[16:32].encode("utf-8")
    iv = iv_token.encode("utf-8")
    raw = json.dumps(payload).encode("utf-8")

    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        from cryptography.hazmat.primitives import padding

        padder = padding.PKCS7(128).padder()
        padded = padder.update(raw) + padder.finalize()
        cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
        encryptor = cipher.encryptor()
        ct = encryptor.update(padded) + encryptor.finalize()
        return base64.b64encode(ct).decode("ascii")
    except ImportError:
        proc = subprocess.run(
            [
                "openssl", "enc", "-e", "-aes-128-cbc",
                "-K", key.hex(),
                "-iv", iv.hex(),
            ],
            input=raw,
            capture_output=True,
            check=True,
        )
        return base64.b64encode(proc.stdout).decode("ascii")


# ============================================================================
# 2. SSDP LAN Discovery (PhotonNet 0x2fc58 - 0x30500)
# ============================================================================

SSDP_MULTICAST_ADDR = "239.255.255.250"
SSDP_PORT = 1900
SSDP_ST_LCD = "ac:3dprinter:lcd"


def ssdp_discover(timeout: float = 3.0, interface_ip: str = "0.0.0.0") -> List[Dict[str, Any]]:
    """
    Broadcasts an SSDP M-SEARCH packet to 239.255.255.250:1900 with `ST: ac:3dprinter:lcd`
    and parses responses from Anycubic SLA printers on the LAN.
    """
    search_msg = (
        f"M-SEARCH * HTTP/1.1\r\n"
        f"HOST: {SSDP_MULTICAST_ADDR}:{SSDP_PORT}\r\n"
        f'MAN: "ssdp:discover"\r\n'
        f"MX: 2\r\n"
        f"ST: {SSDP_ST_LCD}\r\n"
        f"\r\n"
    ).encode("ascii")

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    if interface_ip != "0.0.0.0":
        sock.setsockopt(
            socket.IPPROTO_IP,
            socket.IP_MULTICAST_IF,
            socket.inet_aton(interface_ip),
        )
    sock.settimeout(timeout)

    discovered: Dict[str, Dict[str, Any]] = {}
    try:
        sock.sendto(search_msg, (SSDP_MULTICAST_ADDR, SSDP_PORT))
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            sock.settimeout(remaining)
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                break

            text = data.decode("utf-8", errors="replace")
            headers: Dict[str, str] = {}
            lines = text.split("\r\n")
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().upper()] = v.strip()

            location = headers.get("LOCATION", "")
            usn = headers.get("USN", "")
            server = headers.get("SERVER", "")

            parsed_loc = urllib.parse.urlparse(location)
            query_params = {
                k: v[0] for k, v in urllib.parse.parse_qs(parsed_loc.query).items()
            }

            device_id = ""
            if usn.startswith("uuid:lcd:"):
                device_id = usn.split("uuid:lcd:", 1)[1]

            entry = {
                "source_ip": addr[0],
                "source_port": addr[1],
                "usn": usn,
                "device_id": device_id,
                "server": server,
                "location": location,
                "info_params": query_params,
            }
            key = usn or addr[0]
            discovered[key] = entry
    finally:
        sock.close()

    return list(discovered.values())


# ============================================================================
# 3. HTTP LAN Client (Port 18910 & 50050: /info, /ctrl, /upload)
# ============================================================================

class PhotonHttpClient:
    def __init__(self, ip: str, port: int = 18910, timeout: float = 10.0):
        self.ip = ip
        self.port = port
        self.timeout = timeout
        self.base_url = f"http://{ip}:{port}"

    def get_info(self) -> Dict[str, Any]:
        """ Calls GET http://<ip>:18910/info (PhotonNet 0x2a9f8). """
        url = f"{self.base_url}/info"
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            body = resp.read().decode("utf-8")
            return json.loads(body)

    def post_ctrl(
        self,
        lan_token: Optional[str] = None,
        did: str = "cli",
        ts: Optional[str] = None,
        nonce: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Calls POST http://<ip>:18910/ctrl?ts=...&nonce=...&did=...&sign=...
        and decrypts the AES-128-CBC response payload (PhotonNet 0x27ec4).
        """
        if not lan_token:
            info = self.get_info()
            lan_token = info.get("token")
            if not lan_token:
                raise RuntimeError(f"Printer /info did not return a 'token': {info}")

        if ts is None:
            ts = str(int(time.time() * 1000))
        if nonce is None:
            nonce = "".join(random.choices("0123456789abcdef", k=16))

        sign = compute_ctrl_signature(lan_token, ts, nonce)
        query = urllib.parse.urlencode({
            "ts": ts,
            "nonce": nonce,
            "did": did,
            "sign": sign,
        })
        url = f"{self.base_url}/ctrl?{query}"
        req = urllib.request.Request(
            url,
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            raw_resp = json.loads(resp.read().decode("utf-8"))

        if raw_resp.get("code") != 200:
            raise RuntimeError(f"/ctrl authentication failed: {raw_resp}")

        data_obj = raw_resp.get("data") or {}
        enc_info = data_obj.get("info")
        iv_token = data_obj.get("token")
        if not enc_info or not iv_token:
            raise RuntimeError(f"/ctrl response missing data.info or data.token: {raw_resp}")

        decrypted = decrypt_ctrl_info(enc_info, lan_token, iv_token)
        return {
            "raw_response": raw_resp,
            "lan_token": lan_token,
            "decrypted": decrypted,
        }

    def upload_file(
        self,
        local_path: str,
        remote_filename: Optional[str] = None,
        port: Optional[int] = None,
        show_progress: bool = True,
    ) -> Dict[str, Any]:
        """
        Uploads a model/slice file to /data/models/<remote_filename> via
        POST http://<ip>:<port>/upload/<filename>?md5=<md5> (PhotonNet 0x2b9a8).
        """
        if not os.path.isfile(local_path):
            raise FileNotFoundError(f"Local file not found: {local_path}")

        if remote_filename is None:
            remote_filename = os.path.basename(local_path)

        file_size = os.path.getsize(local_path)
        md5_hash = hashlib.md5()
        with open(local_path, "rb") as f:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                md5_hash.update(chunk)
        file_md5 = md5_hash.hexdigest().lower()

        target_port = port or self.port
        encoded_name = urllib.parse.quote(remote_filename)
        path = f"/upload/{encoded_name}?md5={file_md5}"

        conn = http.client.HTTPConnection(self.ip, target_port, timeout=max(self.timeout, 120.0))
        try:
            conn.putrequest("POST", path)
            conn.putheader("Content-Type", "application/octet-stream")
            conn.putheader("Content-Length", str(file_size))
            conn.putheader("md5", file_md5)
            conn.endheaders()

            sent = 0
            with open(local_path, "rb") as f:
                while True:
                    buf = f.read(256 * 1024)
                    if not buf:
                        break
                    conn.send(buf)
                    sent += len(buf)
                    if show_progress and file_size > 0:
                        pct = (sent * 100.0) / file_size
                        sys.stderr.write(f"\rUploading {remote_filename}: {sent}/{file_size} bytes ({pct:.1f}%)")
                        sys.stderr.flush()
            if show_progress:
                sys.stderr.write("\n")

            resp = conn.getresponse()
            resp_body = resp.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(resp_body)
            except json.JSONDecodeError:
                parsed = {"http_status": resp.status, "raw_body": resp_body}
            parsed["local_md5"] = file_md5
            parsed["local_size"] = file_size
            return parsed
        finally:
            conn.close()


# ============================================================================
# 4. Pure-Python MQTT v3.1.1 over TLSv1.2 Client (Zero external dependencies)
# ============================================================================

class MinimalMqttTlsClient:
    """
    Lightweight, dependency-free MQTT v3.1.1 client over TLSv1.2 for port 8883.
    Supports CONNECT, CONNACK, SUBSCRIBE, SUBACK, PUBLISH (QoS 0 & 1), PUBACK,
    PINGREQ, PINGRESP, and DISCONNECT.
    """

    def __init__(
        self,
        host: str,
        port: int = 8883,
        username: str = "clientUser1",
        password: str = "admin",
        client_id: str = "clientId",
        cacrt_pem: Optional[str] = None,
        insecure: bool = True,
        keepalive: int = 60,
        timeout: float = 10.0,
    ):
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        # Note: PhotonNet (0x53738) runs `mosquitto_ctrl dynsec createClient clientUser1 -c clientId -p admin`
        # which locks `clientUser1` to the literal MQTT ClientId "clientId".
        self.client_id = client_id or "clientId"
        self.cacrt_pem = cacrt_pem
        self.insecure = insecure
        self.keepalive = keepalive
        self.timeout = timeout
        self.sock: Optional[ssl.SSLSocket] = None
        self._next_packet_id = 1
        self._pending_messages: List[Tuple[str, bytes]] = []

    def _get_packet_id(self) -> int:
        pid = self._next_packet_id
        self._next_packet_id = (self._next_packet_id % 65535) + 1
        return pid

    @staticmethod
    def _encode_utf8(s: str) -> bytes:
        b = s.encode("utf-8")
        return struct.pack("!H", len(b)) + b

    @staticmethod
    def _encode_remaining_length(length: int) -> bytes:
        out = bytearray()
        while True:
            digit = length % 128
            length //= 128
            if length > 0:
                digit |= 0x80
            out.append(digit)
            if length == 0:
                break
        return bytes(out)

    def _recv_exact(self, n: int) -> bytes:
        assert self.sock is not None
        buf = bytearray()
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("MQTT socket closed by broker")
            buf.extend(chunk)
        return bytes(buf)

    def _read_packet(self) -> Tuple[int, int, bytes]:
        first = self._recv_exact(1)[0]
        pkt_type = (first >> 4) & 0x0F
        flags = first & 0x0F

        multiplier = 1
        rem_len = 0
        while True:
            b = self._recv_exact(1)[0]
            rem_len += (b & 0x7F) * multiplier
            if (b & 0x80) == 0:
                break
            multiplier *= 128
            if multiplier > 128 * 128 * 128:
                raise ValueError("Malformed MQTT remaining length")

        payload = self._recv_exact(rem_len) if rem_len > 0 else b""
        return pkt_type, flags, payload

    def _open_tls_socket(self) -> ssl.SSLSocket:
        """
        Opens a TLS socket to the MQTT broker with OpenSSL 3.x compatibility fallbacks.

        PhotonNet links against OpenSSL 1.1.1 (libpaho-mqtt3cs.so.1.3.5) with default
        TLSv1.2 ciphers and SECLEVEL=1. Modern OpenSSL 3.5+ defaults to SECLEVEL=2
        (only ~17 strict PFS ciphers) and sends large TLS 1.3 post-quantum key shares
        (X25519MLKEM768), which older IoT MQTT brokers/load balancers reject with
        SSLV3_ALERT_HANDSHAKE_FAILURE.
        """
        profiles: List[Tuple[ssl.TLSVersion, ssl.TLSVersion, str, Optional[str]]] = [
            # 1. Compact TLS 1.2 ClientHello + OpenSSL 1.1-like ciphers (avoids PQ TLS 1.3 issues)
            (ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_2, "DEFAULT:@SECLEVEL=0", self.host),
            # 2. TLS 1.2 + all legacy ciphers (e.g. non-PFS RSA / SHA-1)
            (ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_2, "ALL:@SECLEVEL=0", self.host),
            # 3. Allow TLS 1.3 as well, with SECLEVEL=0
            (ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.MAXIMUM_SUPPORTED, "DEFAULT:@SECLEVEL=0", self.host),
            # 4. TLS 1.2 without SNI
            (ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_2, "ALL:@SECLEVEL=0", None),
            # 5. Legacy TLS (<1.2) fallback
            (ssl.TLSVersion.MINIMUM_SUPPORTED, ssl.TLSVersion.TLSv1_2, "ALL:@SECLEVEL=0", self.host),
        ]

        last_err: Optional[Exception] = None
        for min_ver, max_ver, cipher_str, sni_host in profiles:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0)
            ctx.minimum_version = min_ver
            ctx.maximum_version = max_ver
            try:
                ctx.set_ciphers(cipher_str)
            except ssl.SSLError:
                pass
            if self.cacrt_pem and not self.insecure:
                ctx.load_verify_locations(cadata=self.cacrt_pem)
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_REQUIRED
            else:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE

            raw_sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
            try:
                tls_sock = ctx.wrap_socket(raw_sock, server_hostname=sni_host)
                tls_sock.settimeout(self.timeout)
                return tls_sock
            except ssl.SSLError as exc:
                last_err = exc
                try:
                    raw_sock.close()
                except Exception:
                    pass
                continue
            except Exception:
                try:
                    raw_sock.close()
                except Exception:
                    pass
                raise

        assert last_err is not None
        raise last_err

    def connect(self) -> None:
        self.sock = self._open_tls_socket()

        # MQTT 3.1.1 CONNECT packet
        connect_flags = 0x02  # Clean Session
        if self.username:
            connect_flags |= 0x80
        if self.password:
            connect_flags |= 0x40

        var_header = (
            self._encode_utf8("MQTT")
            + struct.pack("!BBH", 4, connect_flags, self.keepalive)
        )
        payload = self._encode_utf8(self.client_id)
        if self.username:
            payload += self._encode_utf8(self.username)
        if self.password:
            payload += self._encode_utf8(self.password)

        rem = var_header + payload
        pkt = bytes([0x10]) + self._encode_remaining_length(len(rem)) + rem
        self.sock.sendall(pkt)

        pkt_type, _, connack = self._read_packet()
        if pkt_type != 2 or len(connack) < 2 or connack[1] != 0:
            rc = connack[1] if len(connack) >= 2 else -1
            raise RuntimeError(f"MQTT CONNACK failed with return code {rc}")

    def subscribe(self, topics: List[str], qos: int = 0) -> None:
        assert self.sock is not None
        pid = self._get_packet_id()
        var_header = struct.pack("!H", pid)
        payload = b"".join(self._encode_utf8(t) + bytes([qos]) for t in topics)
        rem = var_header + payload
        pkt = bytes([0x82]) + self._encode_remaining_length(len(rem)) + rem
        self.sock.sendall(pkt)

        # Wait for SUBACK (buffer any interleaved PUBLISH packets)
        while True:
            pkt_type, flags, pkt_data = self._read_packet()
            if pkt_type == 9:  # SUBACK
                # Check return codes (0x80 = subscription failure / ACL denied)
                rcs = list(pkt_data[2:])
                if any(rc == 0x80 for rc in rcs):
                    raise RuntimeError(f"MQTT SUBSCRIBE rejected by broker ACL for topics {topics}: rcs={rcs}")
                break
            elif pkt_type == 3:  # Interleaved PUBLISH
                topic, msg_bytes = self._handle_publish_packet(flags, pkt_data)
                self._pending_messages.append((topic, msg_bytes))

    def _handle_publish_packet(self, flags: int, data: bytes) -> Tuple[str, bytes]:
        assert self.sock is not None
        qos = (flags >> 1) & 0x03
        topic_len = struct.unpack("!H", data[:2])[0]
        topic = data[2 : 2 + topic_len].decode("utf-8", errors="replace")
        idx = 2 + topic_len
        if qos > 0:
            pkt_id = struct.unpack("!H", data[idx : idx + 2])[0]
            idx += 2
            self.sock.sendall(struct.pack("!BBH", 0x40, 2, pkt_id))
        return topic, data[idx:]

    def publish(self, topic: str, payload: bytes, qos: int = 0) -> None:
        assert self.sock is not None
        header_byte = 0x30 | ((qos & 0x03) << 1)
        var_header = self._encode_utf8(topic)
        if qos > 0:
            var_header += struct.pack("!H", self._get_packet_id())
        rem = var_header + payload
        pkt = bytes([header_byte]) + self._encode_remaining_length(len(rem)) + rem
        self.sock.sendall(pkt)

    def ping(self) -> None:
        assert self.sock is not None
        self.sock.sendall(b"\xc0\x00")

    def loop_read(
        self,
        on_message: Callable[[str, bytes], bool],
        duration: float = 5.0,
    ) -> None:
        """
        Reads incoming PUBLISH messages until `duration` expires or `on_message` returns True.
        """
        assert self.sock is not None
        deadline = time.monotonic() + duration
        last_ping = time.monotonic()

        # Deliver any PUBLISH packets that arrived before SUBACK
        while self._pending_messages:
            topic, msg_bytes = self._pending_messages.pop(0)
            if on_message(topic, msg_bytes):
                return

        while True:
            now = time.monotonic()
            remaining = deadline - now
            if remaining <= 0:
                break

            if now - last_ping > (self.keepalive / 2):
                self.ping()
                last_ping = now

            self.sock.settimeout(min(remaining, 2.0))
            try:
                pkt_type, flags, data = self._read_packet()
            except socket.timeout:
                continue

            if pkt_type == 3:  # PUBLISH
                topic, msg_bytes = self._handle_publish_packet(flags, data)
                should_stop = on_message(topic, msg_bytes)
                if should_stop:
                    break
            elif pkt_type == 13:  # PINGRESP
                pass

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.sendall(b"\xe0\x00")  # DISCONNECT
            except Exception:
                pass
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None


# ============================================================================
# 5. High-Level Printer Session & MQTT Command Helper
# ============================================================================

class PhotonLanSession:
    def __init__(
        self,
        ip: str,
        http_port: int = 18910,
        mqtt_port: int = 8883,
        lan_token: Optional[str] = None,
        device_id: Optional[str] = None,
        mode_id: str = "131",
        client_id: str = "clientId",
        username: str = "clientUser1",
        password: str = "admin",
        cacrt: Optional[str] = None,
        timeout: float = 10.0,
    ):
        self.ip = ip
        self.http_port = http_port
        self.mqtt_port = mqtt_port
        self.lan_token = lan_token
        self.device_id = device_id
        self.mode_id = mode_id
        self.client_id = client_id
        self.username = username
        self.password = password
        self.cacrt = cacrt
        self.timeout = timeout
        self.http = PhotonHttpClient(ip, port=http_port, timeout=timeout)

    def ensure_credentials(self) -> None:
        """
        If `device_id` is not explicitly provided, automatically performs the
        HTTP `/info` + `/ctrl` handshake to retrieve `deviceId`, `modeId`,
        `clientId`, `username`, `password`, `broker`, and `cacrt`.
        """
        if self.device_id:
            return
        ctrl = self.http.post_ctrl(lan_token=self.lan_token)
        dec = ctrl["decrypted"]
        self.lan_token = ctrl["lan_token"]
        self.device_id = dec.get("deviceId")
        self.mode_id = str(dec.get("modeId") or self.mode_id)
        self.client_id = dec.get("clientId") or self.client_id
        self.username = dec.get("username") or self.username
        self.password = dec.get("password") or self.password
        self.cacrt = dec.get("cacrt") or self.cacrt
        broker = dec.get("broker", "")
        if ":" in broker:
            _, port_str = broker.rsplit(":", 1)
            if port_str.isdigit():
                self.mqtt_port = int(port_str)

    def send_mqtt_command(
        self,
        cmd_type: str,
        action: str,
        data: Any = None,
        wait_seconds: float = 3.0,
        wait_for_msgid: bool = True,
    ) -> List[Dict[str, Any]]:
        """
        Connects to the local MQTT broker on port 8883, subscribes to the ACL-permitted
        report topic (`anycubic/anycubicCloud/v1/printer/+/<modeId>/<deviceId>/+/report`),
        publishes the JSON command envelope to:
          `anycubic/anycubicCloud/v1/cli/printer/<modeId>/<deviceId>/<cmd_type>`
        and collects the responses.
        """
        self.ensure_credentials()
        assert self.device_id is not None

        msgid = str(uuid.uuid4())
        envelope: Dict[str, Any] = {
            "type": cmd_type,
            "action": action,
            "msgid": msgid,
            "timestamp": int(time.time() * 1000),
        }
        if data is not None:
            envelope["data"] = data

        # PhotonNet (0x535e0-0x53770) configures Mosquitto dynamic-security ACLs for `clientUserRole`:
        #   publishClientSend:  anycubic/anycubicCloud/v1/+/printer/<modeId>/<deviceId>/#
        #   subscribePattern:   anycubic/anycubicCloud/v1/printer/+/<modeId>/<deviceId>/+/report
        #   unsubscribePattern: anycubic/anycubicCloud/v1/printer/+/<modeId>/<deviceId>/+/report
        pub_topic = f"anycubic/anycubicCloud/v1/cli/printer/{self.mode_id}/{self.device_id}/{cmd_type}"
        sub_topics = [
            f"anycubic/anycubicCloud/v1/printer/public/{self.mode_id}/{self.device_id}/+/report",
        ]

        client = MinimalMqttTlsClient(
            host=self.ip,
            port=self.mqtt_port,
            username=self.username,
            password=self.password,
            client_id=self.client_id,
            cacrt_pem=self.cacrt,
            timeout=self.timeout,
        )
        responses: List[Dict[str, Any]] = []
        seen_Topics_Payloads = set()

        def on_msg(topic: str, raw: bytes) -> bool:
            key = (topic, raw)
            if key in seen_Topics_Payloads:
                return False
            seen_Topics_Payloads.add(key)

            try:
                parsed = json.loads(raw.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                parsed = {"raw": raw.decode("utf-8", errors="replace")}

            if isinstance(parsed, dict):
                msg_type = parsed.get("type")
                msg_id = parsed.get("msgid")
                # Filter out unsolicited background broadcasts (such as periodic `properties/report`
                # for `resin_temp`) that do not match our command's `msgid` or `cmd_type`.
                if msg_id == msgid:
                    responses.append({"topic": topic, "payload": parsed})
                    if wait_for_msgid:
                        return True
                    return False
                if msg_type != cmd_type:
                    return False
                # Ignore periodic background `properties/report` when waiting for `properties/read` or `write`
                if cmd_type == "properties" and parsed.get("action") == "report" and msg_id != msgid:
                    return False

            entry = {"topic": topic, "payload": parsed}
            responses.append(entry)

            if wait_for_msgid and isinstance(parsed, dict):
                if parsed.get("type") == cmd_type and parsed.get("action") == action:
                    return True
            return False

        try:
            client.connect()
            client.subscribe(sub_topics)
            client.publish(pub_topic, json.dumps(envelope).encode("utf-8"))
            client.loop_read(on_msg, duration=wait_seconds)
        finally:
            client.close()

        return responses

    def listen_mqtt(self, duration: float = 60.0) -> None:
        """
        Subscribes to all printer report topics and prints incoming JSON messages in real time.
        """
        self.ensure_credentials()
        assert self.device_id is not None

        sub_topics = [
            f"anycubic/anycubicCloud/v1/printer/public/{self.mode_id}/{self.device_id}/+/report",
        ]
        client = MinimalMqttTlsClient(
            host=self.ip,
            port=self.mqtt_port,
            username=self.username,
            password=self.password,
            client_id=self.client_id,
            cacrt_pem=self.cacrt,
            timeout=self.timeout,
        )

        def on_msg(topic: str, raw: bytes) -> bool:
            try:
                parsed = json.loads(raw.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                parsed = {"raw": raw.decode("utf-8", errors="replace")}
            print(json.dumps({"timestamp": time.time(), "topic": topic, "payload": parsed}, indent=2))
            sys.stdout.flush()
            return False

        try:
            client.connect()
            client.subscribe(sub_topics)
            sys.stderr.write(
                f"Listening on MQTT {self.ip}:{self.mqtt_port} "
                f"(deviceId={self.device_id}, modeId={self.mode_id}) for {duration}s...\n"
            )
            client.loop_read(on_msg, duration=duration)
        except KeyboardInterrupt:
            pass
        finally:
            client.close()


# ============================================================================
# 6. HTTP-FLV Live Video Stream Helper (libacamera.so on port 18088)
# ============================================================================

def capture_http_flv_stream(
    ip: str,
    output_file: str,
    port: int = 18088,
    path: str = "/live/0",
    duration: float = 10.0,
) -> Dict[str, Any]:
    """
    Connects to the printer's local HTTP-FLV server (http://<ip>:18088/live/0 or /flv)
    and records the live H.264 FLV stream to `output_file` for `duration` seconds.
    """
    url = f"http://{ip}:{port}{path}"
    req = urllib.request.Request(url, method="GET")
    total_bytes = 0
    start_time = time.monotonic()

    with urllib.request.urlopen(req, timeout=10.0) as resp, open(output_file, "wb") as out:
        while time.monotonic() - start_time < duration:
            chunk = resp.read(64 * 1024)
            if not chunk:
                break
            out.write(chunk)
            total_bytes += len(chunk)

    return {
        "stream_url": url,
        "output_file": output_file,
        "bytes_recorded": total_bytes,
        "duration_seconds": round(time.monotonic() - start_time, 2),
    }


# ============================================================================
# 6b. Global Cloud OTA Checker & Downloader (Reverse-engineered from PhotonNet)
# ============================================================================

# Cloud production endpoints & signing constants from PhotonNet (0x60be8, 0x60e68, 0x7e194, 0x7f898)
CLOUD_GLOBAL_CREATE_URL = "https://cloud-universe.anycubic.com/p/p/dms/dms/device/createV2"
CLOUD_GLOBAL_OTA_URL = "https://cloud-universe.anycubic.com/p/p/ota/ota/version/report"
CLOUD_GLOBAL_MQTT_HOST = "mqtt-universe.anycubic.com"
CLOUD_GLOBAL_MQTT_PORT = 8883
CLOUD_GLOBAL_ACCESS_ID = "2N19B88APWACPI9LBMVCL1EG"
CLOUD_GLOBAL_ACCESS_KEY = "MTH3OWJB5ZPJGHAUAD7WFK3JKK8O71X9DOQSIO8I6KV8JHZMTFEKXEQXGRW4"

CLOUD_CN_CREATE_URL = "https://cloud-platform.anycubicloud.com/p/p/dms/dms/device/createV2"
CLOUD_CN_OTA_URL = "https://cloud-platform.anycubicloud.com/p/p/ota/ota/version/report"
CLOUD_CN_MQTT_HOST = "mqtt.anycubic.com"
CLOUD_CN_MQTT_PORT = 8883
CLOUD_CN_ACCESS_ID = "14D7DNG1FYS9YD8IL1K6F5QK"
CLOUD_CN_ACCESS_KEY = "MFDU8HEJ4YCF7D568PLQA1UW1VSB1MZ71Z9VJCRXUNGGR2HCLXNQEQBE7DNR"

CLOUD_SERVERS: Dict[str, Dict[str, Any]] = {
    "global": {
        "create_url": CLOUD_GLOBAL_CREATE_URL,
        "ota_http_url": CLOUD_GLOBAL_OTA_URL,
        "mqtt_host": CLOUD_GLOBAL_MQTT_HOST,
        "mqtt_port": CLOUD_GLOBAL_MQTT_PORT,
        "access_id": CLOUD_GLOBAL_ACCESS_ID,
        "access_key": CLOUD_GLOBAL_ACCESS_KEY,
    },
    "cn": {
        "create_url": CLOUD_CN_CREATE_URL,
        "ota_http_url": CLOUD_CN_OTA_URL,
        "mqtt_host": CLOUD_CN_MQTT_HOST,
        "mqtt_port": CLOUD_CN_MQTT_PORT,
        "access_id": CLOUD_CN_ACCESS_ID,
        "access_key": CLOUD_CN_ACCESS_KEY,
    },
}

CLOUD_SIGN_SALT_1 = "f9b3528877c94d5c9c5af32245db46ef"
CLOUD_SIGN_SALT_2 = "0cf75926606049a3937f56b0373b99fb"


def normalize_firmware_version(raw_version: str) -> str:
    """
    Normalizes a version string such as 'P1-5.0.7.5-20260105-gff249f6d2' -> '5.0.7.5'
    (matching PhotonNet 0x477c4 parsing of /etc/version).
    If already a plain dotted version like '5.0.7.5', returns it unchanged.
    """
    v = raw_version.strip()
    parts = v.split("-")
    if len(parts) >= 3 and "." in parts[1]:
        return parts[1]
    return v


def compute_cloud_http_headers(
    version: str,
    timestamp_ms: Optional[str] = None,
    nonce: Optional[str] = None,
) -> Dict[str, str]:
    """
    Builds the XX-* request headers required by Anycubic Cloud HTTP endpoints
    (PhotonNet 0x7e128-0x7e938):
      XX-Timestamp: <unix ms>
      XX-Nonce:     <uuid4>
      XX-Version:   <firmware version>
      XX-Signature: md5(SALT_1 + timestamp + version + SALT_2 + nonce + SALT_1)
    """
    ts = timestamp_ms if timestamp_ms is not None else str(int(time.time() * 1000))
    nc = nonce if nonce is not None else str(uuid.uuid4())
    sign_input = f"{CLOUD_SIGN_SALT_1}{ts}{version}{CLOUD_SIGN_SALT_2}{nc}{CLOUD_SIGN_SALT_1}"
    sig = hashlib.md5(sign_input.encode("utf-8")).hexdigest().lower()
    return {
        "Accept": "*/*",
        "XX-Timestamp": ts,
        "XX-Nonce": nc,
        "XX-Version": version,
        "XX-Signature": sig,
        "Content-Type": "application/x-www-form-urlencoded",
    }


def encrypt_device_key_rsa_b64(device_key: str, ca_crt_pem: str) -> str:
    """
    Encrypts `device_key` with the RSA public key extracted from the X.509 certificate
    `ca_crt` using RSA_PKCS1_PADDING and returns a single-line Base64 string
    (PhotonNet 0x1f2e4-0x1f5b4).
    """
    plaintext = device_key.encode("utf-8")
    ciphertext: Optional[bytes] = None

    # Method 1: cryptography package (if available)
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives.asymmetric import padding as asym_padding

        cert = x509.load_pem_x509_certificate(ca_crt_pem.encode("utf-8"))
        pub_key = cert.public_key()
        ciphertext = pub_key.encrypt(plaintext, asym_padding.PKCS1v15())
    except ImportError:
        pass

    # Method 2: openssl CLI fallback (matches PhotonNet's OpenSSL calls directly)
    if ciphertext is None:
        pub_proc = subprocess.run(
            ["openssl", "x509", "-pubkey", "-noout"],
            input=ca_crt_pem.encode("utf-8"),
            capture_output=True,
            check=True,
        )
        with tempfile.NamedTemporaryFile(mode="wb", suffix=".pem", delete=False) as tf:
            tf.write(pub_proc.stdout)
            pub_path = tf.name
        try:
            enc_proc = subprocess.run(
                [
                    "openssl",
                    "pkeyutl",
                    "-encrypt",
                    "-pubin",
                    "-inkey",
                    pub_path,
                    "-pkeyopt",
                    "rsa_padding_mode:pkcs1",
                ],
                input=plaintext,
                capture_output=True,
                check=True,
            )
            ciphertext = enc_proc.stdout
        finally:
            try:
                os.unlink(pub_path)
            except OSError:
                pass

    return base64.b64encode(ciphertext).decode("ascii")


def derive_cloud_mqtt_username(device_unionid: str, mqtt_password: str, model_id: int = 131) -> str:
    """
    Computes the Cloud MQTT username (PhotonNet 0x53e44-0x53ec0, 0x1ff54-0x1ff90, 0x1fdd4-0x1fe10):
      md5_hex = md5(device_unionid + mqtt_password + device_unionid).lower()
      username = f"dev|lcd|{model_id}|{md5_hex}"
    Note: PhotonNet logs this as "clientname after md5", but passes it as conn_opts.username
    ([r4+0x2c4] -> [r4+0x1c]) while passing `device_unionid` ([r4+0x2c0]) as MQTTClient_create's clientId.
    """
    raw = f"{device_unionid}{mqtt_password}{device_unionid}".encode("utf-8")
    digest = hashlib.md5(raw).hexdigest().lower()
    return f"dev|lcd|{model_id}|{digest}"


# Backward-compatible alias
derive_cloud_mqtt_client_id = derive_cloud_mqtt_username


def _cloud_http_post_signed(
    url: str,
    payload: Dict[str, Any],
    version: str,
    timeout: float = 15.0,
) -> Tuple[int, str, Dict[str, str], str]:
    """
    Sends a signed POST request matching PhotonNet's libcurl wire format
    (exact XX-* header casing, Accept: */*, no Python-urllib User-Agent).
    """
    headers = compute_cloud_http_headers(version=version)
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")

    parsed_url = urllib.parse.urlparse(url)
    host = parsed_url.hostname or "cloud-universe.anycubic.com"
    port = parsed_url.port or (443 if parsed_url.scheme == "https" else 80)
    path = parsed_url.path or "/"
    if parsed_url.query:
        path = f"{path}?{parsed_url.query}"

    ctx = ssl.create_default_context()
    conn: http.client.HTTPConnection
    if parsed_url.scheme == "https":
        conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.putrequest("POST", path, skip_accept_encoding=True)
        for h_name, h_val in headers.items():
            conn.putheader(h_name, h_val)
        conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)

        resp = conn.getresponse()
        resp_bytes = resp.read()
        resp_text = resp_bytes.decode("utf-8", errors="replace")
        resp_headers = dict(resp.getheaders())
        return resp.status, resp.reason, resp_headers, resp_text
    finally:
        conn.close()


def cloud_create_device_v2(
    machine_id: str,
    machine_mac: str,
    version: str,
    timeout: float = 15.0,
    cache_file: Optional[str] = None,
    server: str = "global",
) -> Dict[str, Any]:
    """
    Calls POST /p/p/dms/dms/device/createV2 on Global or China production servers
    (PhotonNet 0x60ae8-0x61040) to obtain device-level cloud MQTT credentials
    (`device_unionid`, `device_key`, `machine_code`, `ca_crt`).
    No Anycubic user account login is required.
    """
    if server not in CLOUD_SERVERS:
        raise ValueError(f"Unsupported cloud server '{server}' (expected one of {list(CLOUD_SERVERS)})")
    cfg = CLOUD_SERVERS[server]

    if cache_file and os.path.isfile(cache_file):
        with open(cache_file, "r", encoding="utf-8") as f:
            cached = json.load(f)
        if (
            all(k in cached for k in ("device_unionid", "device_key", "ca_crt"))
            and cached.get("_server", server) == server
        ):
            return cached

    create_url = CLOUD_GLOBAL_CREATE_URL if server == "global" else cfg["create_url"]
    status, reason, resp_headers, resp_text = _cloud_http_post_signed(
        url=create_url,
        payload={
            "machine_id": machine_id,
            "machine_mac": machine_mac,
            "access_id": cfg["access_id"],
            "access_key": cfg["access_key"],
        },
        version=version,
        timeout=timeout,
    )
    if status != 200:
        diag_headers = {
            k: v
            for k, v in resp_headers.items()
            if k.lower() in ("server", "content-type", "cf-ray", "x-amz-cf-id", "x-cache", "via")
        }
        snippet = resp_text[:1000]
        raise RuntimeError(
            f"Cloud createV2 HTTP {status} {reason} "
            f"(headers={json.dumps(diag_headers)}): {snippet}"
        )

    try:
        parsed = json.loads(resp_text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Cloud createV2 returned non-JSON response: {resp_text[:1000]}") from exc
    if parsed.get("code") != 1000 or not isinstance(parsed.get("data"), dict):
        raise RuntimeError(f"Cloud createV2 failed: {json.dumps(parsed)}")

    data = parsed["data"]
    for req_key in ("device_unionid", "device_key", "ca_crt"):
        if not data.get(req_key):
            raise RuntimeError(f"Cloud createV2 response missing '{req_key}': {json.dumps(parsed)}")

    if cache_file:
        cache_dir = os.path.dirname(os.path.abspath(cache_file))
        if cache_dir:
            os.makedirs(cache_dir, exist_ok=True)
        to_save = dict(data)
        to_save["_server"] = server
        with open(cache_file, "w", encoding="utf-8") as f:
            json.dump(to_save, f, indent=2)

    return data


def _parse_version_tuple(version_str: str) -> Optional[Tuple[int, ...]]:
    """Parses a dotted numeric version string (e.g. '5.0.7.9') into a tuple of ints."""
    parts = normalize_firmware_version(version_str).strip().split(".")
    nums: List[int] = []
    for p in parts:
        if not p.isdigit():
            return None
        nums.append(int(p))
    return tuple(nums) if nums else None


def is_newer_firmware_version(candidate: str, current: str) -> bool:
    """Returns True if `candidate` is strictly newer than `current`."""
    cand_t = _parse_version_tuple(candidate)
    curr_t = _parse_version_tuple(current)
    if cand_t is not None and curr_t is not None:
        max_len = max(len(cand_t), len(curr_t))
        cand_pad = cand_t + (0,) * (max_len - len(cand_t))
        curr_pad = curr_t + (0,) * (max_len - len(curr_t))
        return cand_pad > curr_pad
    return candidate.strip() != current.strip()


def cloud_check_ota_update(
    machine_id: str,
    machine_mac: str,
    current_version: str,
    model_id: int = 131,
    machine_version: str = "1.0.0.0",
    peripheral_version: Optional[str] = None,
    wait_seconds: float = 8.0,
    timeout: float = 15.0,
    cache_file: Optional[str] = None,
    server: str = "global",
    method: str = "http",
    http_probe: bool = False,
) -> Dict[str, Any]:
    """
    Performs a one-shot Cloud OTA check (Global or China production servers):
      1. Calls createV2 (or loads cached device credentials) to get device_unionid, device_key, ca_crt.
      2. Queries OTA availability via:
         - method="http" (default): signed POST /p/p/ota/ota/version/report (fast, stateless,
           no Cloud MQTT session needed, returns both GA and gray/staged releases).
         - method="mqtt": Cloud MQTT TLSv1.2 ota/reportVersion (PhotonNet 0x53df4-0x54ce4).
         - method="both": queries both HTTP and MQTT and picks the newest version returned.
    """
    if server not in CLOUD_SERVERS:
        raise ValueError(f"Unsupported cloud server '{server}' (expected one of {list(CLOUD_SERVERS)})")
    if http_probe and method == "mqtt":
        method = "both"
    if method not in ("http", "mqtt", "both"):
        raise ValueError(f"Unsupported OTA check method '{method}' (expected http, mqtt, or both)")
    cfg = CLOUD_SERVERS[server]

    norm_version = normalize_firmware_version(current_version)
    periph_version = norm_version if peripheral_version is None else peripheral_version
    dev_creds = cloud_create_device_v2(
        machine_id=machine_id,
        machine_mac=machine_mac,
        version=norm_version,
        timeout=timeout,
        cache_file=cache_file,
        server=server,
    )

    device_unionid = dev_creds["device_unionid"]
    device_key = dev_creds["device_key"]
    ca_crt = dev_creds["ca_crt"]

    received: List[Dict[str, Any]] = []
    mqtt_ota_reply: Optional[Dict[str, Any]] = None
    http_ota_reply: Optional[Dict[str, Any]] = None
    http_probe_result: Optional[Dict[str, Any]] = None

    if method in ("http", "both"):
        h_status, h_reason, _, h_text = _cloud_http_post_signed(
            url=cfg["ota_http_url"],
            payload={
                "device_unionid": device_unionid,
                "machine_id": machine_id,
                "model_id": model_id,
                "machine_version": machine_version,
                "peripheral_version": periph_version,
                "firmware_version": norm_version,
            },
            version=norm_version,
            timeout=timeout,
        )
        try:
            h_body: Any = json.loads(h_text)
        except Exception:
            h_body = h_text[:1000]
        http_probe_result = {
            "url": cfg["ota_http_url"],
            "status": h_status,
            "reason": h_reason,
            "body": h_body,
        }
        if h_status != 200 and method == "http":
            raise RuntimeError(
                f"Cloud HTTP OTA check failed ({h_status} {h_reason}): {h_text[:1000]}"
            )
        if (
            isinstance(h_body, dict)
            and isinstance(h_body.get("data"), dict)
            and (h_body["data"].get("firmware_url") or h_body["data"].get("firmware_version"))
        ):
            http_ota_reply = h_body

    if method in ("mqtt", "both"):
        mqtt_password = encrypt_device_key_rsa_b64(device_key, ca_crt)
        mqtt_username = derive_cloud_mqtt_username(device_unionid, mqtt_password, model_id=model_id)

        # PhotonNet 0x5401c subscribes to the wildcard `#` topic for all server messages
        sub_topic = f"anycubic/anycubicCloud/v1/+/printer/{model_id}/{device_unionid}/#"
        pub_topic = f"anycubic/anycubicCloud/v1/printer/public/{model_id}/{device_unionid}/ota/report"
        will_topic = f"anycubic/anycubicCloud/v1/printer/public/{model_id}/{device_unionid}/lastWill/report"
        info_topic = f"anycubic/anycubicCloud/v1/printer/public/{model_id}/{device_unionid}/info/report"

        now_ms = int(time.time() * 1000)
        online_payload = {
            "type": "lastWill",
            "action": "onlineReport",
            "msgid": str(uuid.uuid4()),
            "state": "online",
            "timestamp": now_ms,
            "code": 200,
            "msg": "device offline",
            "data": None,
        }

        report_payload = {
            "type": "ota",
            "action": "reportVersion",
            "msgid": str(uuid.uuid4()),
            "state": "report-success",
            "msg": "",
            "timestamp": now_ms,
            "code": 200,
            "data": {
                "device_unionid": device_unionid,
                "machine_version": machine_version,
                "peripheral_version": periph_version,
                "firmware_version": norm_version,
            },
        }

        info_payload = {
            "type": "info",
            "action": "report",
            "msgid": str(uuid.uuid4()),
            "state": "done",
            "timestamp": now_ms,
            "code": 200,
            "msg": "",
            "data": {
                "features": {
                    "auto_leveling_support": False,
                    "camera_timelapse_support": False,
                    "delete_batch_support": True,
                    "shengwang_rtc_support": True,
                    "shengwang_rdt_support": True,
                }
            },
        }

        client = MinimalMqttTlsClient(
            host=cfg["mqtt_host"],
            port=cfg["mqtt_port"],
            username=mqtt_username,
            password=mqtt_password,
            client_id=device_unionid,
            cacrt_pem=None,
            insecure=True,  # PhotonNet 0x1fdf4 sets enableServerCertAuth = 0
            keepalive=60,
            timeout=timeout,
        )

        def on_msg(topic: str, raw: bytes) -> bool:
            nonlocal mqtt_ota_reply
            try:
                parsed = json.loads(raw.decode("utf-8", errors="replace"))
            except Exception:
                parsed = {"raw": raw.decode("utf-8", errors="replace")}
            entry = {"topic": topic, "payload": parsed}
            received.append(entry)
            if isinstance(parsed, dict) and parsed.get("type") == "ota":
                action = parsed.get("action")
                data_obj = parsed.get("data")
                if action in ("reportVersion", "update") and isinstance(data_obj, dict):
                    if data_obj.get("firmware_url") or data_obj.get("firmware_version"):
                        mqtt_ota_reply = parsed
                        return True
            return False

        client.connect()
        try:
            client.subscribe([sub_topic], qos=0)
            client.publish(
                will_topic,
                json.dumps(online_payload, separators=(",", ":")).encode("utf-8"),
                qos=0,
            )
            client.publish(
                pub_topic,
                json.dumps(report_payload, separators=(",", ":")).encode("utf-8"),
                qos=0,
            )
            client.publish(
                info_topic,
                json.dumps(info_payload, separators=(",", ":")).encode("utf-8"),
                qos=0,
            )
            client.loop_read(on_msg, duration=wait_seconds)
        finally:
            try:
                offline_payload = {
                    "type": "lastWill",
                    "action": "onlineReport",
                    "msgid": str(uuid.uuid4()),
                    "state": "offline",
                    "timestamp": int(time.time() * 1000),
                    "code": 200,
                    "msg": "device offline",
                    "data": None,
                }
                client.publish(
                    will_topic,
                    json.dumps(offline_payload, separators=(",", ":")).encode("utf-8"),
                    qos=0,
                )
            except Exception:
                pass
            client.close()

    # Pick the best available OTA reply (prefer HTTP or whichever has the newer firmware_version)
    ota_reply: Optional[Dict[str, Any]] = None
    source: Optional[str] = None
    if http_ota_reply and mqtt_ota_reply:
        hv = str(http_ota_reply.get("data", {}).get("firmware_version") or "")
        mv = str(mqtt_ota_reply.get("data", {}).get("firmware_version") or "")
        if mv and hv and is_newer_firmware_version(mv, hv):
            ota_reply = mqtt_ota_reply
            source = "mqtt"
        else:
            ota_reply = http_ota_reply
            source = "http"
    elif http_ota_reply:
        ota_reply = http_ota_reply
        source = "http"
    elif mqtt_ota_reply:
        ota_reply = mqtt_ota_reply
        source = "mqtt"

    ota_data = ota_reply.get("data") if isinstance(ota_reply, dict) and isinstance(ota_reply.get("data"), dict) else {}
    firmware_url = ota_data.get("firmware_url") or ""
    firmware_version = str(ota_data.get("firmware_version") or "").strip()
    update_available = bool(firmware_url) and (
        not firmware_version or is_newer_firmware_version(firmware_version, norm_version)
    )

    out_res: Dict[str, Any] = {
        "server": server,
        "method": method,
        "source": source,
        "machine_id": machine_id,
        "machine_mac": machine_mac,
        "model_id": model_id,
        "device_unionid": device_unionid,
        "current_version": norm_version,
        "update_available": update_available,
        "firmware_version": firmware_version or None,
        "firmware_name": ota_data.get("firmware_name"),
        "firmware_url": firmware_url or None,
        "firmware_size": ota_data.get("firmware_size"),
        "firmware_md5": ota_data.get("firmware_md5"),
        "update_desc": ota_data.get("update_desc"),
        "create_date": ota_data.get("create_date"),
        "gray_support": ota_data.get("gray_support"),
        "release_stage": ota_data.get("release_stage"),
    }
    if received:
        out_res["raw_messages"] = received
    if http_probe_result is not None:
        out_res["http_ota_response"] = http_probe_result
    return out_res


def download_ota_firmware(
    firmware_url: str,
    output_path: Optional[str] = None,
    firmware_name: Optional[str] = None,
    expected_md5: Optional[str] = None,
    expected_size: Optional[int] = None,
    timeout: float = 60.0,
) -> Dict[str, Any]:
    """
    Downloads an OTA .acfimg firmware file from `firmware_url` and verifies its MD5/size
    for offline USB flashing via PhotonUpdate.
    """
    parsed_url = urllib.parse.urlparse(firmware_url)
    if parsed_url.scheme not in ("http", "https"):
        raise ValueError(f"Unsupported firmware URL scheme: {firmware_url}")

    default_name = firmware_name or os.path.basename(urllib.parse.unquote(parsed_url.path)) or "firmware.acfimg"

    if output_path:
        if os.path.isdir(output_path) or output_path.endswith(os.sep):
            os.makedirs(output_path, exist_ok=True)
            dest_path = os.path.join(output_path, default_name)
        else:
            parent = os.path.dirname(os.path.abspath(output_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            dest_path = output_path
    else:
        dest_path = os.path.abspath(default_name)

    md5_hasher = hashlib.md5()
    bytes_written = 0
    last_report = 0

    req = urllib.request.Request(firmware_url, method="GET")
    ctx = ssl.create_default_context()
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx))
    # Avoid sending "User-Agent: Python-urllib/..." which CDNs/WAFs often reject with 403
    opener.addheaders = [("Accept", "*/*")]
    try:
        resp_cm = opener.open(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"Firmware download HTTP {exc.code} {exc.reason}: {err_body}") from exc

    with resp_cm as resp, open(dest_path, "wb") as out:
        total = expected_size
        if not total:
            cl = resp.headers.get("Content-Length")
            if cl and cl.isdigit():
                total = int(cl)
        while True:
            chunk = resp.read(64 * 1024)
            if not chunk:
                break
            out.write(chunk)
            md5_hasher.update(chunk)
            bytes_written += len(chunk)
            if bytes_written - last_report >= 2 * 1024 * 1024:
                if total:
                    pct = (bytes_written / total) * 100.0
                    print(
                        f"Downloading {default_name}: {pct:.1f}% ({bytes_written}/{total} bytes)",
                        file=sys.stderr,
                    )
                else:
                    print(f"Downloading {default_name}: {bytes_written} bytes", file=sys.stderr)
                last_report = bytes_written

    actual_md5 = md5_hasher.hexdigest().lower()
    md5_match: Optional[bool] = None
    if expected_md5:
        md5_match = actual_md5 == expected_md5.strip().lower()
    size_match: Optional[bool] = None
    if expected_size:
        size_match = bytes_written == int(expected_size)

    return {
        "saved_path": dest_path,
        "bytes_downloaded": bytes_written,
        "expected_size": expected_size,
        "size_match": size_match,
        "md5": actual_md5,
        "expected_md5": expected_md5,
        "md5_match": md5_match,
    }


# ============================================================================
# 7. Built-in Protocol Self-Test
# ============================================================================

def run_self_test() -> int:
    """
    Verifies the reverse-engineered MD5 signature algorithm (0x23be4) and
    AES-128-CBC encryption/decryption (0x22e04) against synthetic printer data.
    """
    sample_lan_token = "0123456789abcdefABCDEF0123456789"
    sample_iv_token = "A1b2C3d4E5f6G7h8"
    ts = "1700000000000"
    nonce = "deadbeefcafebabe"

    sign = compute_ctrl_signature(sample_lan_token, ts, nonce)
    expected_h1 = hashlib.md5(b"0123456789abcdef").hexdigest().lower()
    expected_sign = hashlib.md5((expected_h1 + ts + nonce).encode("utf-8")).hexdigest().lower()
    assert sign == expected_sign, f"Signature mismatch: {sign} != {expected_sign}"

    sample_dev_info = {
        "deviceType": "lcd",
        "broker": "192.168.1.50:8883",
        "deviceId": "8f29e0c1a2b3c4d5",
        "username": "clientUser1",
        "password": "admin",
        "modeId": "131",
        "modelName": "Anycubic Photon P1",
        "fileUploadUrl": "http://192.168.1.50:18910/upload/",
    }
    b64_ct = encrypt_ctrl_info(sample_dev_info, sample_lan_token, sample_iv_token)
    decrypted = decrypt_ctrl_info(b64_ct, sample_lan_token, sample_iv_token)
    assert decrypted == sample_dev_info, f"Decryption mismatch: {decrypted}"

    # Verify Global Cloud OTA header signature & MQTT ClientId derivation
    cloud_hdrs = compute_cloud_http_headers(version="5.0.7.5", timestamp_ms=ts, nonce=nonce)
    expected_cloud_sig = hashlib.md5(
        f"{CLOUD_SIGN_SALT_1}{ts}5.0.7.5{CLOUD_SIGN_SALT_2}{nonce}{CLOUD_SIGN_SALT_1}".encode("utf-8")
    ).hexdigest().lower()
    assert cloud_hdrs["XX-Signature"] == expected_cloud_sig, "Cloud XX-Signature mismatch"
    sample_cid = derive_cloud_mqtt_client_id("union123", "pass456", model_id=131)
    assert sample_cid == "dev|lcd|131|" + hashlib.md5(b"union123pass456union123").hexdigest().lower()
    assert normalize_firmware_version("P1-5.0.7.5-20260105-gff249f6d2") == "5.0.7.5"

    print(
        json.dumps(
            {
                "status": "ok",
                "ctrl_signature": sign,
                "aes_128_cbc_roundtrip": "passed",
                "cloud_xx_signature": cloud_hdrs["XX-Signature"],
                "cloud_mqtt_client_id": sample_cid,
                "sample_decrypted_payload": decrypted,
            },
            indent=2,
        )
    )
    return 0


# ============================================================================
# 8. CLI Argument Parser & Dispatch
# ============================================================================

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="photon_lan_cli.py",
        description="Anycubic Photon P1 Local Network (LAN Mode) CLI Tool",
    )
    parser.add_argument("--ip", help="Printer IPv4 address on LAN")
    parser.add_argument("--http-port", type=int, default=18910, help="HTTP port (default: 18910)")
    parser.add_argument("--mqtt-port", type=int, default=8883, help="MQTT TLS port (default: 8883)")
    parser.add_argument("--token", help="32-char lanToken (auto-fetched from /info if omitted)")
    parser.add_argument("--device-id", help="Printer deviceId (auto-fetched from /ctrl if omitted)")
    parser.add_argument("--mode-id", default="131", help="Printer modeId (default: 131 for Photon P1)")
    parser.add_argument("--client-id", default="clientId", help="MQTT ClientId (must be 'clientId' per dynsec config)")
    parser.add_argument("--mqtt-user", default="clientUser1", help="MQTT username (default: clientUser1)")
    parser.add_argument("--mqtt-pass", default="admin", help="MQTT password (default: admin)")
    parser.add_argument("--wait", type=float, default=3.0, help="Seconds to wait for MQTT reply (default: 3.0)")
    parser.add_argument("--timeout", type=float, default=10.0, help="Socket/HTTP timeout in seconds (default: 10.0)")

    sub = parser.add_subparsers(dest="subcommand", required=True)

    # Self-test
    sub.add_parser("selftest", help="Run offline self-test of /ctrl MD5 signing and AES-128-CBC crypto")

    # 1. SSDP Discovery
    p_disc = sub.add_parser("discover", help="Discover Anycubic SLA printers on the LAN via SSDP multicast")
    p_disc.add_argument("--interface-ip", default="0.0.0.0", help="Local interface IP to bind multicast to")

    # 2. HTTP /info & /ctrl & /upload
    sub.add_parser("info", help="HTTP GET /info (port 18910) to retrieve model metadata and lanToken")

    p_auth = sub.add_parser("auth", help="HTTP POST /ctrl (port 18910) to authenticate and decrypt MQTT credentials")
    p_auth.add_argument("--did", default="cli", help="Client identifier string (default: cli)")

    p_up = sub.add_parser("upload", help="HTTP POST /upload/<filename> to upload a slice file to /data/models/")
    p_up.add_argument("file", help="Path to local slice/model file to upload")
    p_up.add_argument("--remote-name", help="Target filename on printer (default: basename of local file)")
    p_up.add_argument("--port", type=int, help="Override upload port (e.g. 18910 or 50050)")

    # 3. MQTT Real-time Listener
    p_listen = sub.add_parser("listen", help="Subscribe and stream all real-time MQTT telemetry/reports")
    p_listen.add_argument("--duration", type=float, default=60.0, help="Listen duration in seconds (default: 60)")

    # 4. Print Commands (type="print")
    p_pstart = sub.add_parser("print-start", help="Start a print job from local storage or USB drive")
    p_pstart.add_argument("filename", help="Filename on printer (e.g. model.photon) or local path if --upload-first")
    p_pstart.add_argument("--filepath", help="Full path on printer (default: /data/models/<filename> or /udisk/<filename>)")
    p_pstart.add_argument("--filetype", type=int, choices=[1, 2], default=1, help="1=local (/data/models), 2=USB (/udisk)")
    p_pstart.add_argument("--taskid", default="1", help="Task ID string (default: '1')")
    p_pstart.add_argument("--task-mode", type=int, default=1, help="Task mode (default: 1)")
    p_pstart.add_argument("--md5", default="", help="Optional file MD5 hex string")
    p_pstart.add_argument("--filesize", type=int, default=0, help="Optional file size in bytes")
    p_pstart.add_argument("--upload-first", action="store_true", help="Upload `filename` via HTTP before starting print")
    p_pstart.add_argument("--dynamic-release", type=int, choices=[0, 1], default=0)
    p_pstart.add_argument("--off-light-comp", type=int, choices=[0, 1], default=0)
    p_pstart.add_argument("--auto-top", type=int, choices=[0, 1], default=0)
    p_pstart.add_argument("--fail-detection", type=int, choices=[0, 1], default=0)
    p_pstart.add_argument("--resin-heat", type=int, choices=[0, 1], default=0)
    p_pstart.add_argument("--ai-detect", type=int, choices=[0, 1], default=0)
    p_pstart.add_argument("--camera-timelapse", type=int, choices=[0, 1], default=0)
    p_pstart.add_argument("--platform-offset-comp", type=int, choices=[0, 1], default=0)

    for act, desc in [
        ("print-pause", "Pause active print job"),
        ("print-resume", "Resume paused print job"),
        ("print-stop", "Stop/cancel active print job"),
        ("print-query", "Query active print job status"),
        ("print-settings", "Query active print task_settings (getTaskSettings)"),
        ("print-monitor", "Check/monitor active print status (monitor)"),
    ]:
        p_act = sub.add_parser(act, help=desc)
        p_act.add_argument("--taskid", default="1", help="Task ID string (default: '1')")

    p_pupd = sub.add_parser("print-update", help="Live-update slice exposure parameters during print")
    p_pupd.add_argument("--taskid", default="1", help="Task ID string")
    p_pupd.add_argument("--on-time", help="Normal exposure time (s), sent as string per PhotonNet")
    p_pupd.add_argument("--off-time", help="Light-off time (s)")
    p_pupd.add_argument("--bottom-time", help="Bottom exposure time (s)")
    p_pupd.add_argument("--bottom-layers", help="Number of bottom layers")
    p_pupd.add_argument("--z-up-height", help="Z lift height (mm)")
    p_pupd.add_argument("--z-up-speed", help="Z lift speed")
    p_pupd.add_argument("--z-down-speed", help="Z retract speed")
    p_pupd.add_argument("--bottom-up-before-wait", help="Bottom wait before lift (s)")
    p_pupd.add_argument("--normal-up-before-wait", help="Normal wait before lift (s)")
    p_pupd.add_argument("--bottom-up-after-wait", help="Bottom wait after lift (s)")
    p_pupd.add_argument("--normal-up-after-wait", help="Normal wait after lift (s)")
    p_pupd.add_argument("--bottom-down-after-wait", help="Bottom wait after retract (s)")

    p_pign = sub.add_parser("print-ignore", help="Ignore pre-print check warnings")
    p_pign.add_argument(
        "ignore_type",
        choices=[
            "model",
            "levelling",
            "platform",
            "resinAutoLoad",
            "ResinOut",
            "resinCyclePrinting",
            "resinCycle",
        ],
        help="Warning type to ignore",
    )

    p_ptrans = sub.add_parser("print-localtasktrans", help="Trigger localtasktrans")
    p_ptrans.add_argument("--taskid", default="1")
    p_ptrans.add_argument("--localtask", required=True)

    # 5. File Management (type="file")
    p_flist = sub.add_parser("file-list", help="List files on local storage, USB drive, or timelapse video storage")
    p_flist.add_argument("target", choices=["local", "udisk", "video"], help="Storage target")
    p_flist.add_argument("--path", default="/", help="Relative directory path inside storage root (default: '/')")

    p_fdel = sub.add_parser("file-delete", help="Delete a file from local, udisk, or video storage")
    p_fdel.add_argument("target", choices=["local", "udisk", "video"], help="Storage target")
    p_fdel.add_argument("filename", help="Filename to delete")
    p_fdel.add_argument("--path", default="/", help="Relative directory path inside storage root (default: '/')")

    p_fbdel = sub.add_parser("file-delete-batch", help="Batch-delete files from local, Udisk, or video storage")
    p_fbdel.add_argument("root", choices=["local", "Udisk", "video"], help="Storage root identifier")
    p_fbdel.add_argument("filenames", nargs="+", help="One or more filenames to delete")
    p_fbdel.add_argument("--path", default="/", help="Relative directory path for files (default: '/')")

    # 6. Z-Axis Control (type="axis")
    p_axm = sub.add_parser("axis-move", help="Move Z-axis (or home)")
    p_axm.add_argument("--axis", type=int, default=1, help="Axis index (default: 1 for Z)")
    p_axm.add_argument("--move-type", type=int, default=1, help="Movement mode/type (default: 1)")
    p_axm.add_argument("--distance", type=float, required=True, help="Distance in mm (negative/positive)")

    p_axc = sub.add_parser("axis-coords", help="Move axis to specified coordinates")
    p_axc.add_argument("--x", type=float, default=0.0)
    p_axc.add_argument("--y", type=float, default=0.0)
    p_axc.add_argument("--z", type=float, required=True)

    # 7. Screen Exposure & Vat Cleaning (type="exposure", "residual", "releaseFilm")
    p_exp = sub.add_parser("exposure-start", help="Run LCD exposure test pattern")
    p_exp.add_argument("--exposure-type", type=int, default=1, help="Pattern type (e.g. 1=full, 2=grid, 3=text)")
    p_exp.add_argument("--index", type=int, default=0, help="Screen/zone index (default: 0)")
    p_exp.add_argument("--time", type=float, default=10.0, help="Exposure duration in seconds (default: 10)")

    p_res = sub.add_parser("residual-clean", help="Run resin vat bottom cleaning exposure")
    p_res.add_argument("--index", type=int, default=0, help="Vat/screen index (default: 0)")
    p_res.add_argument("--time", type=float, default=15.0, help="Cleaning exposure duration in seconds (default: 15)")

    p_fep = sub.add_parser("release-film-reset", help="Reset release film (FEP) usage counter")
    p_fep.add_argument("--type", type=int, default=0, dest="film_type", help="Film counter type (default: 0)")

    # 8. Smart Resin Vat, Auto-Feed & Auto-Operation
    p_vat = sub.add_parser("smart-vat-set", help="Configure smart resin vat heating and cycle status")
    p_vat.add_argument("--cycle-status", type=int, choices=[0, 1], required=True, help="Resin cycle status (0/1)")
    p_vat.add_argument("--heat-status", type=int, choices=[0, 1], required=True, help="Heater enable status (0/1)")
    p_vat.add_argument("--heat-temp", type=int, default=25, help="Target resin temperature in C (default: 25)")

    p_vatc = sub.add_parser("smart-vat-clean", help="Trigger smart resin vat cyclic cleaning")
    p_vatc.add_argument("--type", type=int, default=1, dest="clean_type", help="Cyclic cleaning type (default: 1)")

    sub.add_parser("resin-info", help="Query auto-feed resin unit info (getAutoFeedInfo)")

    p_rfeed = sub.add_parser("resin-feed", help="Start/stop resin feeding or retraction (feedResin)")
    p_rfeed.add_argument("feed_type", type=int, help="Feed action type (e.g. 0=stop, 1=feed, 2=retract)")

    sub.add_parser("auto-op-status", help="Query autoOperation module status (reportStatus)")

    p_aop = sub.add_parser("auto-op-set", help="Update autoOperation module settings (setStatus)")
    p_aop.add_argument("--name", required=True, help="Feature name (e.g. resinHeat, autoTop, failDetection)")
    p_aop.add_argument("--status", type=int, choices=[0, 1], required=True, help="Enable/disable (0 or 1)")
    p_aop.add_argument("--support", type=int, default=1)
    p_aop.add_argument("--editable", type=int, default=1)

    # 9. Properties, Leveling, Light, LAN/Wi-Fi, Peripherals, Version
    p_pread = sub.add_parser("props-read", help="Read printer properties (temp, usage, storage, etc.)")
    p_pread.add_argument(
        "properties",
        nargs="*",
        default=[
            "resin_temp",
            "resin_target_temp",
            "dual_platform_mode_enable",
            "exposure_usage",
            "light_usage",
            "smart_box_installed",
            "layers",
            "times",
            "signal_strength",
            "connect",
            "free_space",
            "total_space",
        ],
        help="Property names to query",
    )

    p_pwrite = sub.add_parser("props-write", help="Write printer property key-values")
    p_pwrite.add_argument(
        "json_kv",
        help='JSON object of properties to write, e.g. \'{"dual_platform_mode_enable": 1}\'',
    )

    sub.add_parser("level-status", help="Query platform leveling status")
    sub.add_parser("light-query", help="Query chamber/status light state")

    p_lctrl = sub.add_parser("light-control", help="Control chamber/status light")
    p_lctrl.add_argument("--type", type=int, default=1, dest="light_type", help="Light type (default: 1)")
    p_lctrl.add_argument("--status", type=int, choices=[0, 1], required=True, help="0=off, 1=on")
    p_lctrl.add_argument("--brightness", type=int, default=100, help="Brightness 0-100 (default: 100)")

    sub.add_parser("lan-info", help="Query printer LAN info (printerName, version, rotate_deg) via MQTT")

    p_ren = sub.add_parser("rename", help="Rename printer on LAN")
    p_ren.add_argument("name", help="New printer name")

    sub.add_parser("network-query", help="Query printer network status via MQTT")
    sub.add_parser("wifi-status", help="Query printer Wi-Fi status via MQTT")
    sub.add_parser("peripherie-query", help="Query connected peripherals (camera, smart vat, air purifier)")
    sub.add_parser("ota-version", help="Query printer firmware version in LAN mode (via lanInfo/query)")
    sub.add_parser("version", help="Query printer firmware version in LAN mode (via lanInfo/query)")

    p_ota_chk = sub.add_parser(
        "ota-check",
        help="One-shot Global Cloud OTA update check (and optional .acfimg download for USB flashing)",
    )
    p_ota_chk.add_argument(
        "--machine-id",
        help="Printer machine_id / deviceId (auto-fetched from LAN /ctrl if --ip is given)",
    )
    p_ota_chk.add_argument(
        "--mac",
        help="Printer Wi-Fi MAC address (auto-fetched from LAN /ctrl if --ip is given)",
    )
    p_ota_chk.add_argument(
        "--version",
        dest="fw_version",
        help="Current firmware version e.g. 5.0.7.5 (auto-fetched via LAN lanInfo/query if omitted; pass explicitly to avoid touching LAN MQTT)",
    )
    p_ota_chk.add_argument(
        "--server",
        choices=["global", "cn"],
        default="global",
        help="Anycubic Cloud region server to query (default: global)",
    )
    p_ota_chk.add_argument(
        "--machine-version",
        default="1.0.0.0",
        help="machine_version field sent to cloud (default: 1.0.0.0, matching PhotonNet)",
    )
    p_ota_chk.add_argument(
        "--peripheral-version",
        default=None,
        help="peripheral_version field sent to cloud (default: same as --version)",
    )
    p_ota_chk.add_argument(
        "--method",
        choices=["http", "mqtt", "both"],
        default="http",
        help="OTA query transport: http (/p/p/ota/ota/version/report, default, fastest), mqtt, or both",
    )
    p_ota_chk.add_argument(
        "--http-probe",
        action="store_true",
        help="Compatibility flag (equivalent to --method both if --method mqtt was selected)",
    )
    p_ota_chk.add_argument(
        "--force-download",
        action="store_true",
        help="Download firmware_url even if firmware_version is not newer than --version",
    )
    p_ota_chk.add_argument(
        "--cloud-wait",
        type=float,
        default=8.0,
        help="Seconds to wait for Global Cloud MQTT OTA response (default: 8.0)",
    )
    p_ota_chk.add_argument(
        "--cache-file",
        help="Optional JSON file to cache/reuse createV2 cloud device credentials",
    )
    p_ota_chk.add_argument(
        "--download",
        action="store_true",
        help="Download the .acfimg firmware update if one is available and verify its MD5",
    )
    p_ota_chk.add_argument(
        "-o",
        "--output",
        help="Output file path or directory when --download is used (default: ./<firmware_name>)",
    )

    # 10. Camera & Live HTTP-FLV Stream (port 18088)
    sub.add_parser("video-start", help="Send MQTT video/startCapture and return LAN HTTP-FLV stream URL")
    sub.add_parser("video-stop", help="Send MQTT video/stopCapture")

    p_vstream = sub.add_parser(
        "video-stream",
        help="Start LAN camera capture and record HTTP-FLV stream from port 18088",
    )
    p_vstream.add_argument("-o", "--output", default="capture.flv", help="Output FLV file path (default: capture.flv)")
    p_vstream.add_argument("--duration", type=float, default=10.0, help="Recording duration in seconds (default: 10)")
    p_vstream.add_argument("--port", type=int, default=18088, help="HTTP-FLV port (default: 18088)")
    p_vstream.add_argument("--path", default="/live/0", help="HTTP-FLV path (/live/0 or /flv)")
    p_vstream.add_argument("--no-mqtt-trigger", action="store_true", help="Connect directly to HTTP-FLV without MQTT startCapture")

    # 11. Chunked MQTT File Transfer (type="fileTransfer")
    p_ft = sub.add_parser("file-transfer", help="Send fileTransfer startTransfer/transferPacket/stopTransfer command")
    p_ft.add_argument("action", choices=["startTransfer", "transferPacket", "stopTransfer"])
    p_ft.add_argument("--file-name", required=True)
    p_ft.add_argument("--packet-index", type=int, default=0)
    p_ft.add_argument("--app-uid", default="cli")

    # 12. Raw MQTT Escape Hatch
    p_raw = sub.add_parser("raw-mqtt", help="Send an arbitrary LAN MQTT command (type, action, JSON data)")
    p_raw.add_argument("type", help="Command type (e.g. print, file, axis, properties)")
    p_raw.add_argument("action", help="Command action (e.g. query, listLocal, move)")
    p_raw.add_argument("--data", default="{}", help="JSON string for the `data` field")

    return parser


def require_ip(args: argparse.Namespace) -> str:
    if not args.ip:
        raise SystemExit("Error: --ip <PRINTER_IP> is required for this command (run `discover` to find printers).")
    return args.ip


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    if args.subcommand == "selftest":
        return run_self_test()

    if args.subcommand == "discover":
        results = ssdp_discover(timeout=args.timeout, interface_ip=args.interface_ip)
        print(json.dumps(results, indent=2))
        return 0

    if args.subcommand == "ota-check":
        machine_id = args.machine_id or args.device_id
        machine_mac = args.mac
        fw_version = args.fw_version
        model_id = int(args.mode_id)

        if args.ip:
            lan_session = PhotonLanSession(
                ip=args.ip,
                http_port=args.http_port,
                mqtt_port=args.mqtt_port,
                lan_token=args.token,
                device_id=args.device_id,
                mode_id=args.mode_id,
                client_id=args.client_id,
                username=args.mqtt_user,
                password=args.mqtt_pass,
                timeout=args.timeout,
            )
            if not machine_id or not machine_mac:
                ctrl_res = lan_session.http.post_ctrl(lan_token=args.token)
                dec = ctrl_res.get("decrypted", {})
                if not machine_id:
                    machine_id = dec.get("deviceId")
                if not machine_mac:
                    machine_mac = dec.get("mac")
                if dec.get("modeId"):
                    model_id = int(dec["modeId"])
            if not fw_version:
                lan_info_msgs = lan_session.send_mqtt_command(
                    "lanInfo",
                    "query",
                    data={},
                    wait_seconds=args.wait,
                )
                for m in lan_info_msgs:
                    payload = m.get("payload", {})
                    if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
                        v = payload["data"].get("version")
                        if v:
                            fw_version = str(v)
                            break

        if not machine_id or not machine_mac or not fw_version:
            missing = [
                name
                for name, val in (
                    ("--machine-id (or --ip)", machine_id),
                    ("--mac (or --ip)", machine_mac),
                    ("--version (or --ip)", fw_version),
                )
                if not val
            ]
            raise SystemExit(f"Error: missing required printer info for ota-check: {', '.join(missing)}")

        result = cloud_check_ota_update(
            machine_id=machine_id,
            machine_mac=machine_mac,
            current_version=fw_version,
            model_id=model_id,
            machine_version=args.machine_version,
            peripheral_version=args.peripheral_version,
            wait_seconds=args.cloud_wait,
            timeout=max(args.timeout, 15.0),
            cache_file=args.cache_file,
            server=args.server,
            method=args.method,
            http_probe=args.http_probe,
        )

        if (args.download or args.force_download) and result.get("firmware_url"):
            if args.force_download or result.get("update_available"):
                dl = download_ota_firmware(
                    firmware_url=result["firmware_url"],
                    output_path=args.output,
                    firmware_name=result.get("firmware_name"),
                    expected_md5=result.get("firmware_md5"),
                    expected_size=result.get("firmware_size"),
                )
                result["download"] = dl
                if dl.get("md5_match") is False:
                    print(json.dumps(result, indent=2))
                    return 2

        print(json.dumps(result, indent=2))
        return 0

    ip = require_ip(args)
    session = PhotonLanSession(
        ip=ip,
        http_port=args.http_port,
        mqtt_port=args.mqtt_port,
        lan_token=args.token,
        device_id=args.device_id,
        mode_id=args.mode_id,
        client_id=args.client_id,
        username=args.mqtt_user,
        password=args.mqtt_pass,
        timeout=args.timeout,
    )

    cmd = args.subcommand

    # HTTP Commands
    if cmd == "info":
        print(json.dumps(session.http.get_info(), indent=2))
        return 0

    if cmd == "auth":
        res = session.http.post_ctrl(lan_token=args.token, did=args.did)
        print(json.dumps(res, indent=2))
        return 0

    if cmd == "upload":
        res = session.http.upload_file(
            local_path=args.file,
            remote_filename=args.remote_name,
            port=args.port,
        )
        print(json.dumps(res, indent=2))
        return 0

    # MQTT Listener
    if cmd == "listen":
        session.listen_mqtt(duration=args.duration)
        return 0

    # Print Commands
    if cmd == "print-start":
        filename = args.filename
        file_md5 = args.md5
        file_size = args.filesize
        filepath = args.filepath

        if args.upload_first:
            up_res = session.http.upload_file(local_path=args.filename)
            filename = os.path.basename(args.filename)
            filepath = up_res.get("filePath") or f"/data/models/{filename}"
            file_md5 = up_res.get("local_md5", file_md5)
            file_size = up_res.get("local_size", file_size)
        elif not filepath:
            base_dir = "/data/models" if args.filetype == 1 else "/udisk"
            filepath = f"{base_dir}/{filename}"

        data = {
            "taskid": str(args.taskid),
            "filetype": args.filetype,
            "task_mode": args.task_mode,
            "filename": filename,
            "filepath": filepath,
            "md5": file_md5,
            "filesize": file_size,
            "task_settings": {
                "dynamicRelease": args.dynamic_release,
                "offLightCompensation": args.off_light_comp,
                "autoTop": args.auto_top,
                "failDetection": args.fail_detection,
                "resinHeat": args.resin_heat,
                "ai_detect": args.ai_detect,
                "camera_timelapse": args.camera_timelapse,
                "platformOffsetComp": args.platform_offset_comp,
            },
        }
        out = session.send_mqtt_command("print", "start", data=data, wait_seconds=args.wait)
        print(json.dumps(out, indent=2))
        return 0

    if cmd in ("print-pause", "print-resume", "print-stop", "print-query", "print-settings", "print-monitor"):
        action_map = {
            "print-pause": "pause",
            "print-resume": "resume",
            "print-stop": "stop",
            "print-query": "query",
            "print-settings": "getTaskSettings",
            "print-monitor": "monitor",
        }
        out = session.send_mqtt_command(
            "print",
            action_map[cmd],
            data={"taskid": str(args.taskid)},
            wait_seconds=args.wait,
        )
        print(json.dumps(out, indent=2))
        return 0

    if cmd == "print-update":
        # PhotonNet (0x572ac-0x57524) checks cJSON_IsString for all slice parameter updates
        data = {"taskid": str(args.taskid)}
        field_map = {
            "on_time": args.on_time,
            "off_time": args.off_time,
            "bottom_time": args.bottom_time,
            "bottom_layers": args.bottom_layers,
            "z_up_height": args.z_up_height,
            "z_up_speed": args.z_up_speed,
            "z_down_speed": args.z_down_speed,
            "bottom_up_before_wait": args.bottom_up_before_wait,
            "normal_up_before_wait": args.normal_up_before_wait,
            "bottom_up_after_wait": args.bottom_up_after_wait,
            "normal_up_after_wait": args.normal_up_after_wait,
            "bottom_down_after_wait": args.bottom_down_after_wait,
        }
        for k, v in field_map.items():
            if v is not None:
                data[k] = str(v)
        out = session.send_mqtt_command("print", "update", data=data, wait_seconds=args.wait)
        print(json.dumps(out, indent=2))
        return 0

    if cmd == "print-ignore":
        out = session.send_mqtt_command(
            "print",
            "ignore",
            data={"ignoreType": args.ignore_type},
            wait_seconds=args.wait,
        )
        print(json.dumps(out, indent=2))
        return 0

    if cmd == "print-localtasktrans":
        out = session.send_mqtt_command(
            "print",
            "localtasktrans",
            data={"taskid": str(args.taskid), "localtask": args.localtask},
            wait_seconds=args.wait,
        )
        print(json.dumps(out, indent=2))
        return 0

    # File Commands
    # Note: PhotonNet (0x76ff8, 0x776cc, 0x778b8) checks `strcmp(path, "/")` and automatically
    # prefixes `/data/models/`, `/udisk`, or `/data/delaycapture` to `path`.
    if cmd == "file-list":
        action_map = {"local": "listLocal", "udisk": "listUdisk", "video": "listVideo"}
        out = session.send_mqtt_command(
            "file",
            action_map[args.target],
            data={"path": args.path},
            wait_seconds=args.wait,
        )
        print(json.dumps(out, indent=2))
        return 0

    if cmd == "file-delete":
        action_map = {"local": "deleteLocal", "udisk": "deleteUdisk", "video": "deleteVideo"}
        out = session.send_mqtt_command(
            "file",
            action_map[args.target],
            data={"filename": args.filename, "path": args.path},
            wait_seconds=args.wait,
        )
        print(json.dumps(out, indent=2))
        return 0

    if cmd == "file-delete-batch":
        files_list = [{"filename": fn, "path": args.path} for fn in args.filenames]
        out = session.send_mqtt_command(
            "file",
            "deleteBatch",
            data={"root": args.root, "files": files_list},
            wait_seconds=args.wait,
        )
        print(json.dumps(out, indent=2))
        return 0

    # Axis Commands
    if cmd == "axis-move":
        out = session.send_mqtt_command(
            "axis",
            "move",
            data={"axis": args.axis, "move_type": args.move_type, "distance": args.distance},
            wait_seconds=args.wait,
        )
        print(json.dumps(out, indent=2))
        return 0

    if cmd == "axis-coords":
        out = session.send_mqtt_command(
            "axis",
            "moveToCoordinates",
            data={"coordinates": {"x": args.x, "y": args.y, "z": args.z}},
            wait_seconds=args.wait,
        )
        print(json.dumps(out, indent=2))
        return 0

    # Exposure, Vat Cleaning, Release Film
    if cmd == "exposure-start":
        out = session.send_mqtt_command(
            "exposure",
            "start",
            data={"exposure_type": args.exposure_type, "index": args.index, "last_time": args.time},
            wait_seconds=args.wait,
        )
        print(json.dumps(out, indent=2))
        return 0

    if cmd == "residual-clean":
        out = session.send_mqtt_command(
            "residual",
            "clean",
            data={"index": args.index, "time": args.time},
            wait_seconds=args.wait,
        )
        print(json.dumps(out, indent=2))
        return 0

    if cmd == "release-film-reset":
        out = session.send_mqtt_command(
            "releaseFilm",
            "reset",
            data={"type": args.film_type},
            wait_seconds=args.wait,
        )
        print(json.dumps(out, indent=2))
        return 0

    # Smart Resin Vat, Auto-Feed, Auto-Operation
    if cmd == "smart-vat-set":
        out = session.send_mqtt_command(
            "smartResinVat",
            "setInfo",
            data={
                "cycle_status": args.cycle_status,
                "heat_info": {"status": args.heat_status, "temp": args.heat_temp},
            },
            wait_seconds=args.wait,
        )
        print(json.dumps(out, indent=2))
        return 0

    if cmd == "smart-vat-clean":
        out = session.send_mqtt_command(
            "smartResinVat",
            "cyclicCleaning",
            data={"type": args.clean_type},
            wait_seconds=args.wait,
        )
        print(json.dumps(out, indent=2))
        return 0

    if cmd == "resin-info":
        out = session.send_mqtt_command("resin", "getAutoFeedInfo", data={"type": 0}, wait_seconds=args.wait)
        print(json.dumps(out, indent=2))
        return 0

    if cmd == "resin-feed":
        out = session.send_mqtt_command(
            "resin",
            "feedResin",
            data={"feed_type": args.feed_type},
            wait_seconds=args.wait,
        )
        print(json.dumps(out, indent=2))
        return 0

    if cmd == "auto-op-status":
        out = session.send_mqtt_command("autoOperation", "reportStatus", data={}, wait_seconds=args.wait)
        print(json.dumps(out, indent=2))
        return 0

    if cmd == "auto-op-set":
        out = session.send_mqtt_command(
            "autoOperation",
            "setStatus",
            data={
                "currentStatus": [
                    {
                        "name": args.name,
                        "status": args.status,
                        "support": args.support,
                        "editable": args.editable,
                    }
                ]
            },
            wait_seconds=args.wait,
        )
        print(json.dumps(out, indent=2))
        return 0

    # Properties, Leveling, Light, LAN/Wi-Fi, Peripherals, OTA
    if cmd == "props-read":
        out = session.send_mqtt_command("properties", "read", data=args.properties, wait_seconds=args.wait)
        print(json.dumps(out, indent=2))
        return 0

    if cmd == "props-write":
        kv = json.loads(args.json_kv)
        out = session.send_mqtt_command("properties", "write", data=kv, wait_seconds=args.wait)
        print(json.dumps(out, indent=2))
        return 0

    if cmd == "level-status":
        out = session.send_mqtt_command("levelStatus", "query", data={}, wait_seconds=args.wait)
        print(json.dumps(out, indent=2))
        return 0

    if cmd == "light-query":
        out = session.send_mqtt_command("light", "query", data={}, wait_seconds=args.wait)
        print(json.dumps(out, indent=2))
        return 0

    if cmd == "light-control":
        out = session.send_mqtt_command(
            "light",
            "control",
            data={"type": args.light_type, "status": args.status, "brightness": args.brightness},
            wait_seconds=args.wait,
        )
        print(json.dumps(out, indent=2))
        return 0

    if cmd in ("lan-info", "ota-version", "version"):
        # Note: `ota/reportVersion` (PhotonNet 0x7712c) checks `m_isConnectCloud` and exits immediately
        # in LAN mode. In LAN mode, firmware version (`version`), `printerName`, and `rotate_deg` are
        # returned by `lanInfo/query` (0x64a58-0x64bc4).
        out = session.send_mqtt_command("lanInfo", "query", data={}, wait_seconds=args.wait)
        print(json.dumps(out, indent=2))
        return 0

    if cmd == "rename":
        out = session.send_mqtt_command(
            "lanInfo",
            "rename",
            data={"printerName": args.name},
            wait_seconds=args.wait,
        )
        print(json.dumps(out, indent=2))
        return 0

    if cmd == "network-query":
        out = session.send_mqtt_command("network", "query", data={}, wait_seconds=args.wait)
        print(json.dumps(out, indent=2))
        return 0

    if cmd == "wifi-status":
        out = session.send_mqtt_command("wifi", "status", data={}, wait_seconds=args.wait)
        print(json.dumps(out, indent=2))
        return 0

    if cmd == "peripherie-query":
        out = session.send_mqtt_command("peripherie", "query", data={}, wait_seconds=args.wait)
        print(json.dumps(out, indent=2))
        return 0

    # Video & Live Stream Commands
    if cmd == "video-start":
        out = session.send_mqtt_command("video", "startCapture", data={}, wait_seconds=args.wait)
        print(json.dumps(out, indent=2))
        return 0

    if cmd == "video-stop":
        out = session.send_mqtt_command("video", "stopCapture", data={}, wait_seconds=args.wait)
        print(json.dumps(out, indent=2))
        return 0

    if cmd == "video-stream":
        mqtt_res = []
        if not args.no_mqtt_trigger:
            mqtt_res = session.send_mqtt_command("video", "startCapture", data={}, wait_seconds=args.wait)
        stream_res = capture_http_flv_stream(
            ip=ip,
            output_file=args.output,
            port=args.port,
            path=args.path,
            duration=args.duration,
        )
        print(json.dumps({"mqtt_start_response": mqtt_res, "stream_capture": stream_res}, indent=2))
        return 0

    # File Transfer (chunked MQTT)
    if cmd == "file-transfer":
        data = {
            "file_name": args.file_name,
            "packet_index": args.packet_index,
            " packets_index": args.packet_index,
            "app_uid": args.app_uid,
        }
        out = session.send_mqtt_command("fileTransfer", args.action, data=data, wait_seconds=args.wait)
        print(json.dumps(out, indent=2))
        return 0

    # Raw MQTT
    if cmd == "raw-mqtt":
        parsed_data = json.loads(args.data)
        out = session.send_mqtt_command(args.type, args.action, data=parsed_data, wait_seconds=args.wait)
        print(json.dumps(out, indent=2))
        return 0

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
