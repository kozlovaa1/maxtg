from websockets.sync.client import connect
from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
import re
from tempfile import TemporaryFile
import threading
from urllib.parse import urljoin, urlsplit
import requests
import websockets
import time
from uuid import uuid4
from max_transport import BinaryWebSocket
from classes import *
from errors import *


class _ConnectionGenerationChangedError(ConnectionError):
    pass


_ATTACHMENT_HOSTS = frozenset({"fd.oneme.ru", "a.oneme.ru"})
_ATTACHMENT_OPCODES = {"FILE": 88, "VIDEO": 83, "VOICE": 301}
_ATTACHMENT_TIMEOUT = 30
_MEDIA_HTTP_HEADERS = {
    "Accept-Encoding": "identity",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://web.max.ru/",
    "Origin": "https://web.max.ru",
}


class _AttachmentDownloadError(OSError):
    pass


def _is_max_attachment_url(url, *, photo=False):
    try:
        target = urlsplit(url)
        if photo:
            trusted = target.hostname == "i.oneme.ru"
        else:
            trusted = (target.hostname in _ATTACHMENT_HOSTS
                       or re.fullmatch(r"maxvd[0-9]+\.okcdn\.ru", target.hostname or ""))
        return (
            target.scheme == "https"
            and trusted
            and target.port in (None, 443)
            and target.username is None
            and target.password is None
        )
    except ValueError:
        return False


def _copy_max_attachment(session, url, output, max_bytes, *, photo=False):
    deadline = time.monotonic() + _ATTACHMENT_TIMEOUT
    for _ in range(4):
        if not _is_max_attachment_url(url, photo=photo):
            raise _AttachmentDownloadError("attachment_host")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _AttachmentDownloadError("attachment_timeout")
        with session.get(url, stream=True, allow_redirects=False,
                         timeout=(min(remaining, 5), min(remaining, 5))) as response:
            if response.is_redirect:
                url = urljoin(url, response.headers["Location"])
                continue
            response.raise_for_status()
            if response.status_code != 200:
                raise _AttachmentDownloadError("attachment_http_status")
            length = response.headers.get("Content-Length", "")
            if length.isdecimal() and int(length) > max_bytes:
                raise _AttachmentDownloadError("attachment_too_large")
            size = 0
            while time.monotonic() < deadline:
                chunk = response.raw.read1(65536, decode_content=True)
                if not chunk:
                    if not size:
                        raise _AttachmentDownloadError("attachment_empty")
                    return
                size += len(chunk)
                if size > max_bytes:
                    raise _AttachmentDownloadError("attachment_too_large")
                output.write(chunk)
            raise _AttachmentDownloadError("attachment_timeout")
    raise _AttachmentDownloadError("attachment_redirect_limit")


def _attachment_url(kind, payload):
    if kind == "VIDEO":
        mp4 = {}
        for key, url in payload.items():
            match = re.fullmatch(r"MP4_([0-9]{1,4})", key) if isinstance(key, str) else None
            if match and isinstance(url, str) and _is_max_attachment_url(url):
                mp4[int(match[1])] = url
        if mp4:
            return mp4[min(mp4)]
    url = payload.get("opus" if kind == "VOICE" else "url")
    return url if isinstance(url, str) and _is_max_attachment_url(url) else None


def _check_download_format(output, kind):
    sample = output.read(128)
    if kind == "PHOTO" and not (
        sample.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a"))
        or (sample.startswith(b"RIFF") and sample[8:12] == b"WEBP")
    ):
        raise _AttachmentDownloadError("unexpected_photo_format")
    if kind == "VOICE" and (not sample.startswith(b"OggS") or b"OpusHead" not in sample):
        raise _AttachmentDownloadError("unexpected_voice_format")
    if kind == "VIDEO" and sample[4:8] != b"ftyp":
        raise _AttachmentDownloadError("unexpected_video_format")
    output.seek(0)


# region class MaxClient
class MaxClient:
    _LOG_LEVELS = {"DEBUG": 10, "INFO": 20, "WARN": 30, "ERROR": 40}
    _MAX_BUFFERED_FRAMES = 1000
    _CHAT_TYPE_LOOKUP_TIMEOUT_SECONDS = 5

    def __init__(self, token: str|None = None, phone: str|None = None):
        """
        Initializes a new instance of the MaxClient class.

        This constructor sets up the client with optional authentication token and phone number.
        It prepares internal state for sequence numbering, user agent generation, WebSocket connection,
        and event handlers.

        Usage:
            ```
            # You can use only token or only phone if have one.
            client = MaxClient(token="token", phone="number")
            # Now you can use client methods like connect(), auth(), etc.
            ```
        """

        # print("Loaded WebMaxLib")

        self._seq = 0

        self.phone_number = phone
        self.auth_token = token
        self.user_agent = self._generate_user_agent()

        self.websocket = None
    
        self._19_payload = None
        self._on_connect = None
        self._on_error = None
        self._error_last = {}
        self._connected = False
        self._t = None
        self._t_stop = False
        self._heartbeat_generation = 0
        self._connection_generation = 0
        self._receive_queue = deque()
        self._chat_types = {}
        self._chat_titles = {}
        configured_log_level = os.getenv("LOG_LEVEL", "INFO").upper()
        self._log_level = configured_log_level if configured_log_level in self._LOG_LEVELS else "INFO"
        self._bot_name = os.getenv("BOT_NAME", os.getenv("HOSTNAME", "maxtg"))
        self._monitor_debug = os.getenv("MONITOR_DEBUG", "").lower() in ("1", "true", "yes", "on")

        self.is_log_in = False
        self.me = None
        self.session_id = int(time.time()*1000)

        self.handlers = []
        self._on_message_event = None

    def _log(self, level: str, event: str, **metadata):
        level = level.upper()
        if self._LOG_LEVELS.get(level, 20) < self._LOG_LEVELS[self._log_level]:
            return
        details = " ".join(f"{key}={value}" for key, value in sorted(metadata.items()))
        suffix = f" {details}" if details else ""
        print(f"[{self._bot_name}] level={level} component=max event={event}{suffix}", flush=True)

    def _advance_connection_generation(self, reason: str):
        dropped = len(self._receive_queue)
        self._connection_generation += 1
        self._receive_queue.clear()
        self._log(
            "WARN" if dropped else "DEBUG",
            "receive_generation_advanced",
            generation=self._connection_generation,
            dropped=dropped,
            reason=reason,
        )

    def _read_websocket_frame(self, timeout=None):
        if self.websocket is None:
            raise RuntimeError("Max websocket is not connected")
        raw_frame = self.websocket.recv() if timeout is None else self.websocket.recv(timeout=timeout)
        if isinstance(raw_frame, dict):
            return raw_frame
        try:
            frame = json.loads(raw_frame)
        except (TypeError, json.JSONDecodeError) as error:
            self._log("ERROR", "receive_invalid_json", error_type=type(error).__name__)
            raise
        if not isinstance(frame, dict):
            self._log("ERROR", "receive_invalid_frame", frame_type=type(frame).__name__)
            raise ValueError("Max websocket frame must be a JSON object")
        return frame

    @staticmethod
    def _is_expected_response(frame, seq, opcode):
        return frame.get("seq") == seq and frame.get("opcode") == opcode

    def _take_buffered_response(self, seq, opcode):
        matched = None
        retained = deque()
        stale_count = 0
        while self._receive_queue:
            generation, frame = self._receive_queue.popleft()
            if generation != self._connection_generation:
                stale_count += 1
                continue
            if matched is None and self._is_expected_response(frame, seq, opcode):
                matched = frame
                continue
            retained.append((generation, frame))
        self._receive_queue = retained
        if stale_count:
            self._log(
                "WARN",
                "receive_stale_frames_discarded",
                count=stale_count,
                generation=self._connection_generation,
            )
        return matched

    def _buffer_frame(self, frame, generation):
        if generation != self._connection_generation:
            self._log(
                "WARN",
                "receive_stale_frame_discarded",
                frame_generation=generation,
                generation=self._connection_generation,
                opcode=frame.get("opcode"),
                seq=frame.get("seq"),
            )
            return
        if len(self._receive_queue) >= self._MAX_BUFFERED_FRAMES:
            self._log(
                "ERROR",
                "receive_buffer_overflow",
                buffered=len(self._receive_queue),
                generation=self._connection_generation,
            )
            raise RuntimeError("Max receive buffer overflow")
        self._receive_queue.append((generation, frame))
        self._log(
            "DEBUG",
            "receive_frame_buffered",
            buffered=len(self._receive_queue),
            generation=generation,
            opcode=frame.get("opcode"),
            seq=frame.get("seq"),
        )

    def _wait_for_response(self, seq, opcode, timeout=None):
        self._log(
            "DEBUG",
            "receive_wait_started",
            buffered=len(self._receive_queue),
            generation=self._connection_generation,
            opcode=opcode,
            seq=seq,
        )
        buffered_response = self._take_buffered_response(seq, opcode)
        if buffered_response is not None:
            self._log(
                "DEBUG",
                "receive_wait_completed",
                generation=self._connection_generation,
                opcode=opcode,
                seq=seq,
                source="buffer",
            )
            return buffered_response

        generation = self._connection_generation
        deadline = time.monotonic() + timeout if timeout is not None else None
        while generation == self._connection_generation:
            if deadline is None:
                frame = self._read_websocket_frame()
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Timed out waiting for MAX response")
                frame = self._read_websocket_frame(timeout=remaining)
            if generation != self._connection_generation:
                raise _ConnectionGenerationChangedError(
                    "MAX connection changed while waiting for response"
                )
            if self._is_expected_response(frame, seq, opcode):
                self._log(
                    "DEBUG",
                    "receive_wait_completed",
                    generation=generation,
                    opcode=opcode,
                    seq=seq,
                    source="websocket",
                )
                return frame
            self._buffer_frame(frame, generation)
        raise _ConnectionGenerationChangedError(
            "MAX connection changed while waiting for response"
        )

    def _next_frame(self, timeout=None):
        while self._receive_queue:
            generation, frame = self._receive_queue.popleft()
            if generation != self._connection_generation:
                self._log(
                    "WARN",
                    "receive_stale_frame_discarded",
                    frame_generation=generation,
                    generation=self._connection_generation,
                    opcode=frame.get("opcode"),
                    seq=frame.get("seq"),
                )
                continue
            self._log(
                "DEBUG",
                "receive_frame_replayed",
                buffered=len(self._receive_queue),
                generation=generation,
                opcode=frame.get("opcode"),
                seq=frame.get("seq"),
            )
            return frame
        return self._read_websocket_frame(timeout=timeout)

    def resolve_attachment_url(self, chat_id, message_id, reference):
        kind, id_field, media_id = reference
        # Lifecycle keys are normalized to strings. MAX expects numeric IDs
        # to be MessagePack integers in attachment lookup requests.
        if isinstance(message_id, str) and re.fullmatch(r"-?[0-9]{1,19}", message_id):
            message_id = int(message_id)
        opcode = _ATTACHMENT_OPCODES[kind]
        seq = self.seq
        self._log("DEBUG", "attachment_lookup_started", attachment_type=kind)
        try:
            self.websocket.send(json.dumps({
                "ver": 11, "cmd": 0, "seq": seq, "opcode": opcode,
                "payload": {"chatId": chat_id, "messageId": message_id, id_field: media_id},
            }))
            frame = self._wait_for_response(seq, opcode, timeout=5)
        except (ConnectionClosedError, ConnectionClosedOK, OSError) as error:
            self._log("WARN", "attachment_lookup_failed", attachment_type=kind,
                      error_code=type(error).__name__)
            return None
        payload = frame.get("payload")
        if not isinstance(payload, dict) or payload.get("error") or payload.get("unsafe") is True:
            self._log("WARN", "attachment_lookup_failed", attachment_type=kind,
                      error_code="rejected")
            return None
        url = _attachment_url(kind, payload)
        if not url:
            self._log("WARN", "attachment_lookup_failed", attachment_type=kind,
                      error_code="invalid_url")
            return None
        self._log("DEBUG", "attachment_lookup_completed", attachment_type=kind)
        return url

    @contextmanager
    def open_attachment(self, url, max_bytes, attachment_type):
        self._log("DEBUG", "attachment_download_started", attachment_type=attachment_type)
        with TemporaryFile() as output:
            try:
                with requests.Session() as session:
                    session.trust_env = False
                    session.headers.update(_MEDIA_HTTP_HEADERS)
                    _copy_max_attachment(session, url, output, max_bytes, photo=attachment_type == "PHOTO")
                output.seek(0)
                _check_download_format(output, attachment_type)
            except Exception as error:
                error_code = str(error) if isinstance(error, _AttachmentDownloadError) else type(error).__name__
                self._log("WARN", "attachment_download_failed", attachment_type=attachment_type,
                          error_code=error_code)
                raise OSError("attachment_download_failed") from None
            self._log("DEBUG", "attachment_download_completed", attachment_type=attachment_type)
            yield output

    def transfer_while_receiving(self, transfer):
        # Only the listener reads MAX frames. Queue them until the current
        # message finishes so any edits or removes follow its create.
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="MaxMedia") as executor:
            future = executor.submit(transfer)
            generation = self._connection_generation
            while not future.done() and len(self._receive_queue) < self._MAX_BUFFERED_FRAMES:
                try:
                    frame = self._read_websocket_frame(timeout=0.1)
                except TimeoutError:
                    continue
                except (ConnectionClosedError, ConnectionClosedOK, OSError, ValueError):
                    break
                if frame.get("opcode") == 1:
                    self._process_message(frame)
                else:
                    self._buffer_frame(frame, generation)
            return future.result()

    def _log_message_event_probe(self, frame, event):
        if not self._monitor_debug and self._log_level != "DEBUG":
            return
        self._log(
            "INFO" if self._monitor_debug else "DEBUG",
            "message_event_observed",
            opcode=event.opcode,
            cmd=event.cmd,
            seq=event.seq,
            chat_id=event.chat_id,
            chat_type=event.chat_type,
            chat_type_source=event.chat_type_source,
            message_id=event.message_id,
            status=event.status or "none",
            event_type=event.event_type,
            has_id=event.message_id is not None,
            has_time=event.time is not None,
            has_update_time=event.update_time is not None,
            has_sender=event.sender is not None,
            has_text=event.text is not None,
            attaches=len(event.attaches),
        )

    def _cache_chat_type(self, chat_id, chat_type, source):
        normalized_chat_type = normalize_chat_type(chat_type)
        if chat_id is None or normalized_chat_type == CHAT_TYPE_UNKNOWN:
            return False
        self._chat_types[chat_id] = normalized_chat_type
        self._log(
            "DEBUG",
            "chat_type_cached",
            chat_id=chat_id,
            chat_type=normalized_chat_type,
            chat_type_source=source,
        )
        return True

    def _cache_login_chat_types(self, chats):
        if not isinstance(chats, list):
            return
        cached = 0
        for chat in chats:
            if not isinstance(chat, dict):
                continue
            chat_id_value = chat.get("id")
            if chat_id_value is None:
                chat_id_value = chat.get("chatId")
            try:
                chat_id = int(chat_id_value)
            except (TypeError, ValueError):
                chat_id = None
            if self._cache_chat_type(chat_id, chat.get("type"), "login"):
                cached += 1
                self._cache_chat_title(chat_id, chat)
        self._log("DEBUG", "chat_type_login_cache_loaded", cached=cached)

    def _cache_chat_title(self, chat_id, chat):
        if chat_id is None or "title" not in chat:
            return
        title = chat["title"]
        if isinstance(title, str) and title.strip():
            self._chat_titles[chat_id] = title.strip()
        else:
            self._chat_titles.pop(chat_id, None)

    def get_cached_chat_title(self, chat_id):
        if self._chat_types.get(chat_id) in ("CHAT", "CHANNEL"):
            return self._chat_titles.get(chat_id)
        return None

    def _event_with_cached_chat_type(self, event):
        if event.chat_type != CHAT_TYPE_UNKNOWN or event.chat_id is None:
            if event.chat_type != CHAT_TYPE_UNKNOWN:
                self._cache_chat_type(event.chat_id, event.chat_type, event.chat_type_source)
            return event
        cached_chat_type = self._chat_types.get(event.chat_id)
        if cached_chat_type is None:
            return event
        return event.with_chat_type(cached_chat_type, "cache")

    @staticmethod
    def _chat_type_from_lookup_response(response, expected_chat_id):
        payload = response.get("payload") if isinstance(response, dict) else None
        chat = payload.get("chat") if isinstance(payload, dict) else None
        if not isinstance(chat, dict):
            return CHAT_TYPE_UNKNOWN
        chat_id_value = chat.get("id")
        if chat_id_value is None:
            chat_id_value = chat.get("chatId")
        try:
            chat_id = int(chat_id_value)
        except (TypeError, ValueError):
            return CHAT_TYPE_UNKNOWN
        if chat_id != expected_chat_id:
            return CHAT_TYPE_UNKNOWN
        return normalize_chat_type(chat.get("type"))

    def get_chat_type(self, chat_id):
        cached_chat_type = self._chat_types.get(chat_id)
        if cached_chat_type is not None:
            self._log(
                "DEBUG",
                "chat_type_cache_hit",
                chat_id=chat_id,
                chat_type=cached_chat_type,
            )
            return cached_chat_type, "cache"

        if self.websocket is None or not self._connected:
            self._log("WARN", "chat_type_lookup_unavailable", chat_id=chat_id)
            return CHAT_TYPE_UNKNOWN, "lookup_unavailable"

        seq = self.seq
        self._log("DEBUG", "chat_type_lookup_started", chat_id=chat_id, opcode=61, seq=seq)
        try:
            self.websocket.send(
                json.dumps(
                    {
                        "ver": 11,
                        "cmd": 0,
                        "seq": seq,
                        "opcode": 61,
                        "payload": {"chatId": chat_id},
                    }
                )
            )
            response = self._wait_for_response(
                seq,
                61,
                timeout=self._CHAT_TYPE_LOOKUP_TIMEOUT_SECONDS,
            )
        except _ConnectionGenerationChangedError:
            self._log(
                "WARN",
                "chat_type_lookup_connection_changed",
                chat_id=chat_id,
                opcode=61,
            )
            return CHAT_TYPE_UNKNOWN, "lookup_connection_changed"
        except TimeoutError:
            self._log("WARN", "chat_type_lookup_timeout", chat_id=chat_id, opcode=61)
            return CHAT_TYPE_UNKNOWN, "lookup_timeout"
        except Exception as error:
            self._log(
                "ERROR",
                "chat_type_lookup_failed",
                chat_id=chat_id,
                error_type=type(error).__name__,
                opcode=61,
            )
            return CHAT_TYPE_UNKNOWN, "lookup_failed"

        chat_type = self._chat_type_from_lookup_response(response, chat_id)
        if chat_type == CHAT_TYPE_UNKNOWN:
            self._log(
                "WARN",
                "chat_type_lookup_unknown_response",
                chat_id=chat_id,
                opcode=61,
            )
            return CHAT_TYPE_UNKNOWN, "lookup_unknown"

        self._cache_chat_type(chat_id, chat_type, "lookup")
        self._cache_chat_title(chat_id, response["payload"]["chat"])
        self._log(
            "INFO",
            "chat_type_lookup_completed",
            chat_id=chat_id,
            chat_type=chat_type,
        )
        return chat_type, "lookup"

    # region seq
    @property
    def seq(self):
        current_seq = self._seq
        self._seq = (self._seq + 1) % 65536
        return current_seq
    
    # region cid
    @property
    def cid(self):
        return int(time.time() * 1000)
    
    # region marker
    @property
    def marker(self):
        return int("900"+str(int(time.time())))

    def _report_error(self, key: str, text: str, cooldown: int = 60):
        print(text, flush=True)
        now = time.time()
        if now - self._error_last.get(key, 0) < cooldown:
            return
        self._error_last[key] = now
        if self._on_error:
            try:
                self._on_error(key, text)
            except Exception as e:
                print("Monitor callback error:", e, flush=True)

    def _auth_failure_details(self, response):
        payload = response.get("payload") if isinstance(response, dict) else None
        if isinstance(payload, dict):
            error = payload.get("error")
            message = payload.get("localizedMessage") or payload.get("message")
            if error or message:
                return f"{error}: {message}"
            return str(payload)
        return str(response)

    # region _generate_user_agent()
    def _generate_user_agent(self) -> str:
        return json.dumps({
            "ver": 11,
            "cmd": 0,
            "seq": self.seq,
            "opcode": 6,
            "payload": {
                "userAgent": {
                    "deviceType": "WEB",
                    "locale": "en",
                    "osVersion": "Windows",
                    "deviceName": "WebMax Lib",
                    "headerUserAgent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/117.0.0.0 Safari/537.36",
                    "deviceLocale": "en",
                    "appVersion": "4.8.42",
                    "screen": "1920x1080 1.0x",
                    "timezone": "UTC"
                },
                "deviceId": str(uuid4())
            }
        })

    # region connect()
    def connect(self, _f=None):
        """
        Establishes a WebSocket connection to the server.

        This method connects to the WebSocket endpoint, sends the user agent, and authenticates using the token.
        It sets the client to connected state and retrieves the user profile.

        Usage:
            ```
            # You can use only token or only phone if have one.
            client = MaxClient(token="token", phone="number")
            client.connect()
            # Call this after setting the auth_token to establish the connection.
            ```
        """
        if self._connected:
            return
        headers = [
            ("Origin", "https://web.oneme.ru"),
            ("Pragma", "no-cache"),
            ("Cache-Control", "no-cache"),
            ("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/117.0.0.0 Safari/537.36")
        ]
        self.websocket = BinaryWebSocket(connect("wss://api.oneme.ru/websocket", additional_headers=headers))
        self._advance_connection_generation("connect")
        self.websocket.send(self.user_agent)
        self._read_websocket_frame()

        if _f:
            return

        seq = self.seq
        self.websocket.send(json.dumps({
            "ver": 11,
            "cmd": 0,
            "seq": seq,
            "opcode": 19, 
            "payload": {
                "interactive": True,
                "token": self.auth_token,
                "chatsSync": 0,
                "contactsSync": 0,
                "presenceSync": 0,
                "draftsSync": 0,
                "chatsCount": 40
            }
        }))

        response = self._read_websocket_frame()
        p = response.get("payload") if isinstance(response, dict) else None
        if not isinstance(p, dict) or "profile" not in p:
            details = self._auth_failure_details(response)
            self._report_error("max-auth", f"Max auth/connect failed: {details}", cooldown=0)
            raise RuntimeError(f"Max auth/connect failed: {details}")
        profile = p['profile']
        if isinstance(profile, dict) and isinstance(profile.get('contact'), dict):
            profile = profile['contact']
        usr = User(self, profile)
        self.me = usr
        self._cache_login_chat_types(p.get("chats"))
        self._connected = True

        if self._on_connect:
            self._on_connect()

    # region disconnect()
    def disconnect(self):
        """
        Closes the WebSocket connection and resets the client state.

        This method safely disconnects from the server and resets internal flags and sequence.

        Usage:
            ```
            # You can use only token or only phone if have one.
            client = MaxClient(token="token", phone="number")
            client.disconnect()
            # Call this to cleanly close the connection when done.
            ```
        """
        if not self._connected:
            return
        if self.websocket:
            self.websocket.close()
            self._seq = 0
        self._heartbeat_generation += 1
        self._advance_connection_generation("disconnect")
        self._connected = False
        self.websocket = None

    def _reset_connection_state(self):
        self._heartbeat_generation += 1
        self._advance_connection_generation("reset")
        try:
            if self.websocket:
                self.websocket.close()
        except:
            pass
        self.websocket = None
        self._connected = False
        self._seq = 0
        self.user_agent = self._generate_user_agent()

    # region set_token()
    def set_token(self, token):
        """
        Sets the authentication token for the client.

        This updates the auth_token used for connecting to the server.

        Usage:
            ```
            # You can use only token or only phone if have one.
            client = MaxClient(token="token", phone="number")
            client.set_token("new_auth_token")
            # Use this to update the token before connecting or reconnecting.
            ```
        """
        self.auth_token = token

    # region _hlprocessor()
    def _hlprocessor(self, msg: Message):
        """Internal worker. Don't touch."""
        for filter, func in self.handlers:
            if filter(self, msg):
                func(self, msg)
                return  

    def _start_heartbeat(self):
        self._heartbeat_generation += 1
        generation = self._heartbeat_generation
        threading.Thread(
            target=self._heartbeat,
            args=(generation,),
            name="WebMaxHeartbeat",
            daemon=True,
        ).start()

    def _heartbeat(self, generation):
        """Отправляет пинг серверу каждые 25 секунд"""
        while self._connected and not self._t_stop and generation == self._heartbeat_generation:
            try:
                self.websocket.send(json.dumps({
                    "ver": 11,
                    "cmd": 0,
                    "seq": self.seq,
                    "opcode": 1,
                    "payload": {"interactive": False}
                }))
            except Exception as e:
                print(f"Heartbeat error: {e}", flush=True)
            time.sleep(25)


    # region _listener()
    def _listener(self):
        """Listener with batch processing for multiple messages"""
        while not self._t_stop:
            try:
                if self.websocket is None or not self._connected:
                    time.sleep(3)
                    try:
                        self.connect()
                    except Exception as e:
                        self._report_error("max-reconnect", f"Max reconnect failed: {e}")
                        time.sleep(5)
                        continue
                    else:
                        print("Max websocket reconnected", flush=True)
                        self._start_heartbeat()

                # Получаем первое сообщение
                recv = self._next_frame()
                
                # Обрабатываем первое сообщение
                self._process_message(recv)
                
                # Проверяем, есть ли еще сообщения в буфере
                while True:
                    try:
                        # Пытаемся получить следующее сообщение с таймаутом 0.01 сек
                        next_msg = self._next_frame(timeout=0.01)
                        self._process_message(next_msg)
                    except TimeoutError:
                        # Больше нет сообщений в буфере
                        break
                    except ConnectionClosedError:
                        break
                        
            except (ConnectionClosedError, ConnectionClosedOK) as e:
                if isinstance(e, ConnectionClosedOK):
                    self._log("INFO", "websocket_closed_normally", action="reconnect")
                self._reset_connection_state()
                time.sleep(3)
                try:
                    self.connect()
                except Exception as ee:
                    self._report_error("max-reconnect", f"Max websocket closed and reconnect failed: {ee}. Close reason: {e}")
                    time.sleep(5)
                else:
                    print("Max websocket reconnected", flush=True)
                    self._start_heartbeat()
                    continue

            except Exception as e:
                self._report_error("max-listener", f"Max listener error: {e}")
                self._reset_connection_state()
                time.sleep(5)
                continue

    def _process_message(self, recv):
        """Process a single message"""
        opcode = recv.get("opcode")
        payload = recv.get("payload")

        match opcode:
            case 1:
                # The heartbeat thread sends requests. Never answer a response with another request.
                if recv.get("cmd") != 0:
                    return
                seq = recv.get("seq")
                if type(seq) is not int or not 0 <= seq <= 0xFFFF:
                    return
                try:
                    self.websocket.send(json.dumps({
                        "ver": 11,
                        "cmd": 1,
                        "seq": seq,
                        "opcode": 1,
                        "payload": None
                    }))
                except Exception as error:
                    self._log("WARN", "heartbeat_reply_failed", fix="[FIX]", seq=seq,
                              error_type=type(error).__name__)
                else:
                    self._log("DEBUG", "heartbeat_request_acknowledged", fix="[FIX]", seq=seq)

            case 128:
                try:
                    event = self._event_with_cached_chat_type(MaxMessageEvent.from_frame(recv))
                    if isinstance(payload, dict):
                        chat = payload.get("chat")
                        if isinstance(chat, dict):
                            self._cache_chat_title(event.chat_id, chat)
                    self._log_message_event_probe(recv, event)
                    if self._on_message_event:
                        self._on_message_event(self, event)
                    elif event.event_type != "unknown":
                        self._hlprocessor(event.to_message(self))
                    else:
                        self._log(
                            "WARN",
                            "message_event_ignored",
                            opcode=event.opcode,
                            status=event.status or "none",
                            reason="unknown_or_incomplete",
                        )
                except Exception as e:
                    self._report_error("max-message-processing", f"Ошибка обработки сообщения: {e}")

            case _:
                pass


    # region run()
    def run(self):
        """
        Starts the client by connecting and launching the listener thread.

        This connects to the server and begins listening for messages in a background thread.

        Usage:
            ```
            # You can use only token or only phone if have one.
            client = MaxClient(token="token", phone="number")
            client.run()
            ```
        """
        self.connect()
        self._t = threading.Thread(target=self._listener, name="WebMaxListener")
        self._t.daemon = True  # Добавляем daemon=True для автоматического завершения
        self._t.start()
        self._start_heartbeat()
    
    def stop(self):
        """
        Stops the listener thread and disconnects from the server.

        This signals the listener to stop and closes the connection.

        Usage:
            ```
            # You can use only token or only phone if have one.
            client = MaxClient(token="token", phone="number")

            @client.on_connect # Using onconnect decorator
            def onconnect():
                client.stop() # Stops client after run

            client.run()
            ```
        """
        self._t_stop = True
        self.disconnect()

    # region _start_auth()
    def _start_auth(self, phone_number) -> dict:
        """
        Initiates the authentication process by sending a phone number to receive a verification code.

        This sends a request to start authentication and returns the server response.

        Usage:
            ```
            # You can use only token or only phone if have one.
            client = MaxClient(token="token", phone="number")
            response = client._start_auth("your_phone_number")
            ```
        """
        self.connect(_f=1)
        if self.is_log_in:
            raise ValueError("Client is logged in now")

        seq = self.seq
        self.websocket.send(json.dumps({
            "ver": 11,
            "cmd": 0,
            "seq": seq,
            "opcode": 17,
            "payload": {
                "phone": phone_number,
                "type": "START_AUTH",
                "language": "ru"
            }
        }))

        return self._wait_for_response(seq, 17) # experimental
    
    # region _check_code()
    def _check_code(self, token, code) -> dict:
        seq = self.seq
        self.websocket.send(json.dumps({
            "ver": 11,
            "cmd": 0,
            "seq": seq,
            "opcode": 18,
            "payload": {
                "token": token,
                "verifyCode": code,
                "authTokenType": "CHECK_CODE"
            }
        }))

        token_resp = self._wait_for_response(seq, 18)
        payload = token_resp['payload']
        error = token_resp['payload'].get("error", None)

        if error == "verify.code.wrong":
            raise VerifyCodeWrong(payload["error"], payload["title"])
        return token_resp

    # region auth()
    def auth(self, phone_number: str):
        """
        Performs the full authentication process interactively.

        This connects, starts auth, prompts for the code, verifies it, and sets the auth_token.
        Returns the User object for the authenticated user.

        Usage:
        ```
        user = client.auth("+7xxxxxxxxxx")
        # Follow the prompt to enter the SMS code.
        ```
        """

        code_resp = self._start_auth(phone_number)

        if code_resp.get('payload', {}).get('error'):
            raise ValueError(code_resp['payload']['error'] + ": " + code_resp['payload']['localizedMessage'])
            
        token = code_resp['payload']['token']
        print(f"Auth token received. Please enter the code sent to your phone.\n")

        while True:
            try:
                code = input("Auth code: ")
                token_resp = self._check_code(token, code)

                payload = token_resp['payload']
                break

            except VerifyCodeWrong as vcw:
                print(f"{vcw.title} ({vcw.error})")
                continue

            except Exception as e:
                print(e)
                continue

        self.auth_token = payload['tokenAttrs']['LOGIN']['token']
        usr = User(self, payload['profile'])
        self.me = usr
        return self.me

    # region get_chats()
    # DONT USE THIS! BROKEN
    # def get_chats(self, count = 40) -> dict:
    #     if not self.auth_token:
    #         raise ValueError("No auth token provided. Please authenticate first.")

    #     self.websocket.send(json.dumps({
    #         "ver": 11,
    #         "cmd": 0,
    #         "seq": self.seq,
    #         "opcode": 19,
    #         "payload": {
    #             "interactive": True,
    #             "token": self.auth_token,
    #             "chatsSync": 0,
    #             "contactsSync": 0,
    #             "presenceSync": 0,
    #             "draftsSync": 0,
    #             "chatsCount": count
    #         }
    #     }))

    #     response = json.loads(self.websocket.recv())
    #     return response

    # region send_message()
    def send_message(self, chat_id: int, text: str, reply_id: str|int = None, notify: bool = True):
        """
        Sends a text message to a specified chat.

        This method constructs and sends a text message to the given chat ID, with an optional reply to another message.
        It waits for the server response with the matching sequence number and returns a `Message` object.

        Args:
            chat_id (int): The ID of the chat to send the message to.
            text (str): The text content of the message.
            reply_id (str | int, optional): The ID of the message to reply to. Defaults to None.
            notify (bool, optional): Whether to notify chat participants. Defaults to True.

        Returns:
            Message: A `Message` object representing the sent message.

        Raises:
            ValueError: If the client is not connected or authenticated.
            Exception: If the server response cannot be parsed into a `Message` object.

        Usage:
            ```python
            # Send a simple message
            msg = client.send_message(12345678, "Hello, world!")
            
            # Send a message with a reply
            msg = client.send_message(12345678, "Replying to you!", reply_id=987654)
            ```
        """
        seq = self.seq
        j = {
            "ver":11,
            "cmd":0,
            "seq":seq,
            "opcode":64,
            "payload": {
                "chatId":chat_id,
                "message": {
                    "text":text,
                    "cid": self.cid,
                    "elements":[],
                    "attaches":[]
                },
                "notify": notify
            }
        }

        if reply_id:
            j["payload"]["message"]["link"] = {
                "type": "REPLY",
                "messageId": str(reply_id)
            }

        self.websocket.send(json.dumps(j))
        recv = self._wait_for_response(seq, 64)
        payload = recv["payload"]
        try:
            msg = Message(self, payload["chatId"], **payload["message"])
        
            return msg
        except:
            raise

    # region delete_message()
    def delete_message(self, chat_id: int, message_ids: list[str], for_me: bool = False):
        """
        Deletes one or more messages from a specified chat.

        This method sends a request to delete messages identified by their IDs in the given chat.
        The `for_me` parameter determines whether the deletion is only for the current user or for all chat participants.

        Args:
            chat_id (int): The ID of the chat containing the messages.
            message_ids (list[str]): A list of message IDs to delete.
            for_me (bool, optional): If True, deletes the messages only for the current user. Defaults to False.

        Raises:
            ValueError: If the client is not connected or authenticated.

        Usage:
            ```python
            # Delete messages for all participants
            client.delete_message(12345678, ["1000121", "1000122"])
            
            # Delete messages only for the current user
            client.delete_message(12345678, ["1000120"], for_me=True)
            ```
        """
        self.websocket.send(json.dumps({
            "ver":11,
            "cmd":0,
            "seq":self.seq,
            "opcode":66,
            "payload": {
                "chatId":chat_id,
                "messageIds": message_ids,
                "forMe": for_me
            }
        }))

    # region edit_message()
    def edit_message(self, chat_id: int, message_id: str|int, text: str):
        """
        Edits the text of an existing message in a specified chat.

        This method sends a request to update the text of a message identified by its ID in the given chat.
        It waits for the server response with the matching sequence number and returns the updated `Message` object.

        Args:
            chat_id (int): The ID of the chat containing the message.
            message_id (str | int): The ID of the message to edit.
            text (str): The new text content for the message.

        Returns:
            Message: A `Message` object representing the edited message.

        Raises:
            ValueError: If the client is not connected, not authenticated, or the response cannot be parsed.

        Usage:
            ```python
            # Edit an existing message
            updated_msg = client.edit_message(12345678, "12111121", "New text")
            ```
        """
        seq = self.seq
        self.websocket.send(json.dumps({
            "ver": 11,
            "cmd": 0,
            "seq": seq,
            "opcode": 67,
            "payload": {
                "chatId": chat_id,
                "messageId": str(message_id),
                "text": text,
                "elements": [],
                "attachments": []
            }
        }))

        recv = self._wait_for_response(seq, 67)
        payload = recv["payload"]
        msg = Message(self, chat_id, **payload["message"])
        
        return msg
    
    # region pin_chat()
    def pin_chat(self, chat_id: int|str):
        j = {
            "ver": 11,
            "cmd": 0,
            "seq": self.seq,
            "opcode": 22,
            "payload": {
                "settings": {
                    "chats": {
                        str(chat_id): {
                            "favIndex": int(time.time()*1000)
                        }
                    }
                }
            }
        }
        self.websocket.send(json.dumps(j))
        return True

    # region unpin_chat()
    def unpin_chat(self, chat_id: int|str):
        j = {
            "ver": 11,
            "cmd": 0,
            "seq": self.seq,
            "opcode": 22,
            "payload": {
                "settings": {
                    "chats": {
                        str(chat_id): {
                            "favIndex": 0
                        }
                    }
                }
            }
        }
        self.websocket.send(json.dumps(j))
        return True
    
    # region get_user()
    def get_user(self, **kwargs):
        """
        Retrieves a user's profile by their ID or phone number.

        Args:
            - id (int, optional) : The contact ID of the user to retrieve.
            - phone (str, optional) : The phone number of the user to retrieve.
            - chat_id (int, optional) : The chat ID with the user to retrieve.

        Returns:
            User: A `User` object representing the retrieved user's profile.

        Raises:
            ValueError: If neither `id` nor `phone` is provided, or if the client is not connected or authenticated.
            WebSocketError: If there is an issue with the WebSocket communication.

        Usage:
            ```python
            # Get user by ID
            user = client.get_user(id="123456")
            print(user.contact.names[0].name)  # Prints the user's full name

            # Get user by phone number
            user = client.get_user(phone="+7xxxxxxxxxx")
            print(user.contact.phone)  # Prints the user's phone number
        """
        id = kwargs.get('id')
        phone = kwargs.get('phone')
        chat_id = kwargs.get('chat_id')
        _f = kwargs.get("_f")
        seq = self.seq

        if id:
            j = {"ver":11,"cmd":0,"seq":seq,"opcode":32,"payload":{"contactIds":[id]}}
        elif phone:
            j = {"ver":11,"cmd":0,"seq":seq,"opcode":46,"payload":{"phone":str(phone)}}
        elif chat_id:
            id = self.me.contact.id ^ chat_id
            j = {"ver":11,"cmd":0,"seq":seq,"opcode":32,"payload":{"contactIds":[id]}}
        else:
            raise ValueError("no `id` or `phone` or `chat_id` provided")
        
        self.websocket.send(json.dumps(j))
        recv = self._wait_for_response(seq, j["opcode"])

        payload = recv["payload"]

        error = payload.get("error")

        if error:
            raise UserNotFound(error, payload["message"]+f": {phone}")

        if id:
            contact = payload["contacts"][0]
        if phone:
            payload["contact"]["phone"] = phone
            contact = payload["contact"]

        return User(self, contact, _f)

    # region session_exit()
    def session_exit(self):
        """Terminates active session token. **There no way back.**"""
        j = {"ver":11,"cmd":0,"seq":self.seq,"opcode":20,"payload":{}}
        self.websocket.send(json.dumps(j))
        self.disconnect()
        return True
    
    # region set_reaction()
    def set_reaction(self, chat_id, message_id, reaction: EMOJIS):
        """
        Sets a reaction to a specific message in a chat.

        This function sends a reaction to a message and return a Reactions object.

        Args:
            chat_id (str): The unique identifier of the chat.
            message_id (str): The unique identifier of the message.
            reaction (EMOJIS): The emoji reaction to be set, using the EMOJIS enumeration.

        Returns:
            Reactions: An object containing information about the updated message reactions,
                    including counters for each emoji, your own reaction, and the total count.
        """
        seq = self.seq
        j = {"ver":11,"cmd":0,"seq":seq,"opcode":178,"payload":{"chatId":chat_id,"messageId":message_id,"reaction":{"reactionType":"EMOJI","id":reaction}}}
        self.websocket.send(json.dumps(j))
        recv = self._wait_for_response(seq, 178)

        payload = recv["payload"] # {"ver":11,"cmd":1,"seq":79,"opcode":178,"payload":{"reactionInfo":{"counters":[{"count":1,"reaction":"â¤ï¸"}],"yourReaction":"â¤ï¸","totalCount":1}}}
        
        return Reactions(**payload)
    
    # region contact_add()
    def contact_add(self, user_id: int):
        seq = self.seq
        j = {"ver":11, "cmd":0, "seq":seq, "opcode":34, "payload":{"contactId": user_id, "action": "ADD"}}
        self.websocket.send(json.dumps(j))
        recv = self._wait_for_response(seq, 34)
        payload = recv["payload"]

        return User(self, payload["contact"])
    
    # region contact_remove()
    def contact_remove(self, user_id: int):
        seq = self.seq
        j = {"ver":11, "cmd":0, "seq":seq, "opcode":34, "payload":{"contactId": user_id, "action": "REMOVE"}}
        self.websocket.send(json.dumps(j))
        self._wait_for_response(seq, 34)
            
        return True
    
    # region contact_block()
    def contact_block(self, user_id: int):
        seq = self.seq
        j = {"ver":11, "cmd":0, "seq":seq, "opcode":34, "payload":{"contactId": user_id, "action": "BLOCK"}}
        self.websocket.send(json.dumps(j))
        self._wait_for_response(seq, 34)
            
        return True
    
    # region contact_unblock()
    def contact_unblock(self, user_id: int):
        seq = self.seq
        j = {"ver":11, "cmd":0, "seq":seq, "opcode":34, "payload":{"contactId": user_id, "action": "UNBLOCK"}}
        self.websocket.send(json.dumps(j))
        self._wait_for_response(seq, 34)
            
        return True
                
    # region @on_message()
    def on_message(self, filters):
        """
        Decorator to register a handler for a specific message type.

        This allows defining functions to handle certain events or messages by text key.

        Usage:
        ```
        from max import MaxClient as Client
        from filters import filters
        from classes import Message

        client = Client("token")

        @client.on_message(filters.command("hello"))
        def command_hello(client: Client, message: Message):
            message.reply("Max - самый забагованный мессенджер.")
        # The decorated function will be called when the filter event occurs.

        client.run()
        ```
        """
        def decorator(func):
            self.handlers.append((filters, func))
            return func

        return decorator

    def on_message_event(self, func):
        """Registers a side-effect-free MAX message event handler."""
        self._on_message_event = func
        return func
    
    #region @on_connect
    def on_connect(self, func):
        """
        Registers a callback function to be called upon successful connection.

        This sets a handler that is invoked after connecting and authenticating.

        Usage:
        ```
        from max import MaxClient as Client

        client = Client("token")

        @client.on_connect
        def on_connect_handler():
            print("Connected!")
        # The function will be called automatically on connect.
        client.run()
        ```
        """
        self._on_connect = func
        return func

    def on_error(self, func):
        self._on_error = func
        return func
