import os, re, signal, struct, subprocess, urllib.parse, threading, time, asyncio, random, sys, logging, warnings, html, queue, weakref, collections
from flask import Flask, request, Response, stream_with_context
from dotenv import load_dotenv
import requests, sentry_sdk, yt_dlp
from sentry_sdk.integrations.flask import FlaskIntegration
from logging.handlers import RotatingFileHandler

# --- Logging ---
log_file = os.getenv("LOG_FILE", "/root/logs/app.log")
log_handlers = [logging.StreamHandler(sys.stdout)]
try:
    log_dir = os.path.dirname(os.path.abspath(log_file))
    if log_dir:
        os.makedirs(log_dir, exist_ok=True)
    log_handlers.insert(0, RotatingFileHandler(log_file, maxBytes=20*1024*1024, backupCount=3))
except OSError:
    pass
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s: %(message)s',
                    handlers=log_handlers)
logger = logging.getLogger("RiiTube")
warnings.filterwarnings("ignore", category=UserWarning)
for name in ["pproxy", "asyncio", "urllib3", "waitress"]:
    logging.getLogger(name).setLevel(logging.ERROR)

# --- Configuration ---
load_dotenv(".env")
COOKIE_FILE = os.getenv("COOKIE_FILE", "cookieyoutube.txt")
COOKIE_FILE_DAILYMOTION = os.getenv("COOKIE_FILE_DAILYMOTION", "cookiedailymotion.txt")
COOKIE_FILE_VIMEO = os.getenv("COOKIE_FILE_VIMEO", "cookievimeo.txt")
POT_PROVIDER_URL = os.getenv("POT_PROVIDER_URL", "http://127.0.0.1:4416").rstrip("/")  # base address of the bgutil HTTP server, not a token endpoint
SEARCH_PAGE_SIZE = 20
MAX_PAGE = max(1, int(os.getenv("MAX_PAGE", 50)))
VIDEO_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")
ALT_SITE_ID_RE = re.compile(r"[A-Za-z0-9_-]+")
DM_ID_RE = re.compile(r"[A-Za-z0-9]+")
CHANNEL_ID_RE = re.compile(r"UC[A-Za-z0-9_-]{22}")
LANG_RE = re.compile(r"[A-Za-z-]*")
PROXY_CREDS_RE = re.compile(r"(https?://)[^/@\s]+:[^/@\s]+@")
VTT_CUE_RE = re.compile(r"(\d+:)?(\d\d):(\d\d)\.(\d{3})\s+-->\s+(\d+:)?(\d\d):(\d\d)\.(\d{3})")
VTT_TAG_RE = re.compile(r"<[^>]*>")
VTT_BLOCK_RE = re.compile(r"\n\n+")
CHANNEL_TAB_SUFFIX_RE = re.compile(r"/(?:videos|featured|streams|shorts|playlists|community)$")
PORT = int(os.getenv("PORT", 5001))
YOUTUBE_MAX_CONCURRENT = max(1, int(os.getenv("YOUTUBE_MAX_CONCURRENT", 4)))
# Above the guaranteed YOUTUBE_MAX_CONCURRENT, extra start-ups are admitted up to the ceiling
# only while this container's cgroup shows spare CPU and memory.
YOUTUBE_MAX_CONCURRENT_CEILING = max(YOUTUBE_MAX_CONCURRENT, int(os.getenv("YOUTUBE_MAX_CONCURRENT_CEILING", 24)))
CPU_PRESSURE_LIMIT = float(os.getenv("CPU_PRESSURE_LIMIT", 25))  # cgroup cpu.pressure "some avg10", percent
MEM_HEADROOM_MB = int(os.getenv("MEM_HEADROOM_MB", 512))
CGROUP_DIR = os.getenv("CGROUP_DIR", "/sys/fs/cgroup")
# A long video's MP4 index (moov) can be tens of MB. The Wii must download and parse all of
# it before the first frame, so it sits buffering. Above this size the stream is remuxed
# (no re-encode) to fragmented MP4, whose index is tiny.
MOOV_REMUX_BYTES = int(os.getenv("MOOV_REMUX_BYTES", 2 * 1024 * 1024))
FRAG_MP4_FLAGS = ["-movflags", "frag_keyframe+empty_moov+default_base_moof", "-f", "mp4", "pipe:1"]
YOUTUBE_MAX_RETRIES = max(1,int(os.getenv("YOUTUBE_MAX_RETRIES", 3)))
# 0 = no cap. Streams are paced by the Wii and dead clients are dropped by waitress's
# channel_timeout, so a hard cap only cuts off people watching long videos.
MAX_STREAM_SECONDS = int(os.getenv("MAX_STREAM_SECONDS", 0))
# Every viewer occupies one waitress thread for the whole video.
WAITRESS_THREADS = int(os.getenv("WAITRESS_THREADS", 256))
# Seconds a connection may send nothing before it's dropped (covers a paused Wii).
CHANNEL_TIMEOUT = int(os.getenv("CHANNEL_TIMEOUT", 600))
FIRST_BYTE_SECONDS = int(os.getenv("FIRST_BYTE_SECONDS", 60))
SLOT_WAIT_SECONDS = int(os.getenv("SLOT_WAIT_SECONDS", 25))
FAIL_CACHE_SECONDS = int(os.getenv("FAIL_CACHE_SECONDS", 45))
FAST_FIRST_ATTEMPT = os.getenv("FAST_FIRST_ATTEMPT") == "1"  # experimental: 403s when the video needs the pre-roll ad wait
FAST_YTDLP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ytdlp_fast.py")

# Set NO_PROXY globally
NO_PROXY_LIST = os.getenv("NO_PROXY_LIST", "127.0.0.1,localhost,::1,10.126.200.241")
os.environ["NO_PROXY"] = NO_PROXY_LIST

if os.getenv("SENTRY_DSN"):
    sentry_sdk.init(dsn=os.getenv("SENTRY_DSN"), integrations=[FlaskIntegration()], traces_sample_rate=0)

# --- Proxy ---
_cached_proxy_host = None
_cached_proxy_time = 0.0
_proxy_lock = threading.Lock()
_headroom_cache = (0.0, False)
_headroom_warned = False
_headroom_lock = threading.Lock()
_tls = threading.local()

def _http_session():
    """Thread-local requests.Session for HTTP keep-alive / proxy tunnel reuse."""
    sess = getattr(_tls, "session", None)
    if sess is None:
        sess = requests.Session()
        _tls.session = sess
    return sess

def _redact_proxy(text):
    """Mask embedded credentials in proxy URLs before logging."""
    return PROXY_CREDS_RE.sub(r"\1***@", str(text))

def _single_line(value):
    return " ".join(str(value).splitlines())

def _parse_page(raw):
    try:
        return min(MAX_PAGE, max(1, int(raw)))
    except (TypeError, ValueError):
        return 1

def _has_headroom():
    """True when this container's cgroup has spare CPU and memory. Cached for 2s.
    Any read failure means no headroom, so the limit falls back to the guaranteed floor."""
    global _headroom_cache, _headroom_warned
    now = time.monotonic()
    with _headroom_lock:
        cached_at, cached_ok = _headroom_cache
    if now - cached_at < 2:
        return cached_ok
    ok = False
    try:
        with open(f"{CGROUP_DIR}/cpu.pressure") as f:
            cpu_some = float(f.readline().split("avg10=")[1].split()[0])
        with open(f"{CGROUP_DIR}/memory.current") as f:
            mem_current = int(f.read())
        with open(f"{CGROUP_DIR}/memory.max") as f:
            raw = f.read().strip()
        mem_max = None if raw == "max" else int(raw)
        inactive_file = 0
        with open(f"{CGROUP_DIR}/memory.stat") as f:
            for line in f:
                if line.startswith("inactive_file "):
                    inactive_file = int(line.split()[1])
                    break
        mem_ok = mem_max is None or (mem_max - mem_current + inactive_file) >= MEM_HEADROOM_MB * 1024 * 1024
        ok = cpu_some < CPU_PRESSURE_LIMIT and mem_ok
    except Exception as e:
        if not _headroom_warned:
            _headroom_warned = True
            logger.warning(f"Could not read cgroup load ({e}); using the base slot limit")
    with _headroom_lock:
        _headroom_cache = (now, ok)
    return ok

class AdaptiveSlots:
    """YOUTUBE_MAX_CONCURRENT start-ups are always allowed; more, up to the ceiling,
    only while the container has headroom."""
    def __init__(self, floor, ceiling):
        self.floor, self.ceiling, self.active = floor, ceiling, 0
        self.cond = threading.Condition()

    def acquire(self, timeout):
        deadline = time.monotonic() + timeout
        with self.cond:
            while True:
                if self.active < self.floor or (self.active < self.ceiling and _has_headroom()):
                    self.active += 1
                    if self.active > self.floor:
                        logger.info(f"Above base slot limit: {self.active}/{self.ceiling} YouTube start-ups")
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                # Re-check periodically: headroom can appear without any release.
                self.cond.wait(min(remaining, 1.0))

    def release(self):
        with self.cond:
            self.active = max(0, self.active - 1)
            self.cond.notify()

_youtube_download_slots = AdaptiveSlots(YOUTUBE_MAX_CONCURRENT, YOUTUBE_MAX_CONCURRENT_CEILING)
# url -> expiry. A video that just failed every attempt is refused instantly instead of
# letting the Wii's automatic retries re-burn a download slot for ~30s each time.
_failed_urls = {}
_failed_lock = threading.Lock()
def _recently_failed(url):
    with _failed_lock:
        exp = _failed_urls.get(url)
        if exp and exp > time.time():
            return True
        _failed_urls.pop(url, None)
        if len(_failed_urls) > 500:
            now = time.time()
            for k in [k for k, v in _failed_urls.items() if v <= now]:
                _failed_urls.pop(k, None)
    return False

def get_proxy(force_refresh=False):
    global _cached_proxy_host, _cached_proxy_time
    user, pw = os.getenv("WINDSCRIBE_USERNAME"), os.getenv("WINDSCRIBE_PASSWORD")
    if not (user and pw): return None
    
    # Fallback hosts in case API call fails
    fallback_hosts = [
        "us-east-052.totallyacdn.com",
        "us-east-150.totallyacdn.com",
        "us-east-121.totallyacdn.com",
        "us-central-117.totallyacdn.com"
    ]
    with _proxy_lock:
        now = time.monotonic()
        previous_server = _cached_proxy_host
        server = os.getenv("WINDSCRIBE_SERVER")

        if not server and previous_server and not force_refresh and (now - _cached_proxy_time < 600):
            server = previous_server
        elif not server:
            candidates = [host for host in fallback_hosts if host != previous_server] or fallback_hosts
            server = random.choice(candidates)
            try:
                # Fetch a healthy host. A retry explicitly excludes the host that just failed.
                with _http_session().get("https://assets.windscribe.com/serverlist/firefox/1/1", headers={"User-Agent": "Mozilla/5.0"}, timeout=5) as r:
                    resp = r.json()
                us_hosts = []
                for loc in resp.get("data", []):
                    if loc.get("country_code") == "US":
                        for group in loc.get("groups", []):
                            for host in group.get("hosts", []):
                                if host.get("health", 0) >= 3:
                                    us_hosts.append(host["hostname"])

                candidates = [host for host in us_hosts if host != previous_server] or us_hosts
                if candidates:
                    server = random.choice(candidates)
            except Exception as e:
                logger.warning(f"Failed to fetch Windscribe server list (using fallback): {e}")

            _cached_proxy_host = server
            _cached_proxy_time = now
            logger.info(f"Selected Windscribe proxy host: {server} (forced={force_refresh})")
    
    # Windscribe HTTPS proxy on 443 REQUIRES https:// scheme for proper TLS handshake/SNI
    return f"https://{urllib.parse.quote(user, safe='')}:{urllib.parse.quote(pw, safe='')}@{server}:443"

def _moov_size(head):
    """Size of the moov box if it precedes mdat in these leading bytes, else 0."""
    i = 0
    while i + 8 <= len(head):
        size, kind = struct.unpack(">I4s", head[i:i + 8])
        if size == 1:
            if i + 16 > len(head):
                return 0
            size = struct.unpack(">Q", head[i + 8:i + 16])[0]
            if size < 16:
                return 0
        if kind == b"moov":
            return size
        if kind == b"mdat" or size < 8:
            return 0
        i += size
    return 0

def _pump(head, src, dst):
    """Feed already-read bytes, then the rest of src, into dst (ffmpeg's stdin)."""
    try:
        dst.write(head)
        while True:
            chunk = src.read(65536)
            if not chunk:
                break
            dst.write(chunk)
    except (BrokenPipeError, ValueError, OSError):
        pass
    finally:
        for pipe in (dst, src):
            try:
                pipe.close()
            except Exception:
                pass

def stream_video(url):
    is_dailymotion = "dailymotion.com" in url or "dai.ly" in url
    is_youtube = "youtube" in url or "youtu.be" in url
    is_vimeo = "vimeo.com" in url

    max_retries = YOUTUBE_MAX_RETRIES if is_youtube else 2
    slot_acquired = False

    if is_youtube:
        if _recently_failed(url):
            logger.warning(f"Refusing {url}: failed recently (cached for {FAIL_CACHE_SECONDS}s)")
            return
        wait_started = time.monotonic()
        if not _youtube_download_slots.acquire(timeout=SLOT_WAIT_SECONDS):
            logger.warning(f"No YouTube download slot free after {SLOT_WAIT_SECONDS}s for {url}")
            return
        slot_acquired = True
        waited = time.monotonic() - wait_started
        if waited >= 0.1:
            logger.info(f"Waited {waited:.2f}s for a YouTube download slot")

    try:
        for attempt in range(max_retries):
            proxy = None if is_vimeo else get_proxy(force_refresh=is_youtube and attempt > 0)
            # First YouTube attempt skips yt-dlp's forced pre-roll-ad wait (13-18s). If the video
            # does require the ad, that 403s with no data and the retry uses stock yt-dlp.
            if FAST_FIRST_ATTEMPT and is_youtube and attempt == 0 and os.path.exists(FAST_YTDLP):
                cmd = [sys.executable, FAST_YTDLP, url, "-o", "-", "--no-part"]
            else:
                cmd = [sys.executable, "-m", "yt_dlp", url, "-o", "-", "--no-part"]
            cookie_file = None
            if is_youtube:
                # Public videos normally do not need the shared cookie session. Save it
                # as a final fallback so normal traffic does not exhaust that session.
                if attempt == max_retries - 1:
                    cookie_file = COOKIE_FILE
                cmd.extend(["--impersonate", "chrome-110:windows-10"])
                player_client = "player_client=mweb" if attempt == 0 else "player_client=mweb,web_embedded,android"
                cmd.extend(["--extractor-args", f"youtube:{player_client}"])
                cmd.extend(["--extractor-args", f"youtubepot-bgutilhttp:base_url={POT_PROVIDER_URL}"])
            elif is_vimeo:
                cookie_file = COOKIE_FILE_VIMEO
            elif is_dailymotion:
                cookie_file = COOKIE_FILE_DAILYMOTION

            if is_dailymotion:
                cmd.extend(["-f", "best[width<=641]/best[height<=480]/best"])
            elif is_vimeo:
                cmd.extend(["-f", "ba+bv[width<=641]/best[height<=480]/best"])
            else:
                cmd.extend(["-f", "18/best[ext=mp4][height<=480]/best[width<=641]/best"])

            use_cookies = bool(cookie_file and os.path.exists(cookie_file))
            if use_cookies:
                cmd.extend(["--cookies", cookie_file])

            env = os.environ.copy()
            env["NO_PROXY"] = NO_PROXY_LIST
            if proxy:
                env["HTTP_PROXY"] = proxy
                env["HTTPS_PROXY"] = proxy
            else:
                env.pop("HTTP_PROXY", None)
                env.pop("HTTPS_PROXY", None)

            cmd.extend(["--no-check-certificate", "--socket-timeout", "30", "--no-playlist"])
            if is_youtube:
                # Live broadcasts have no fixed-length format and would otherwise be
                # piped indefinitely. Finished streams/premieres (was_live) are normal VODs.
                cmd.extend(["--match-filter", "!is_live"])
            logger.info(
                f"Streaming {url} (Attempt {attempt+1}/{max_retries}, "
                f"Proxy: {'Yes' if proxy else 'No'}, Cookies: {'Yes' if use_cookies else 'No'})"
            )

            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                preexec_fn=os.setpgrp, env=env
            )
            ffmpeg_proc = None

            if is_dailymotion:
                ffmpeg_cmd = ["ffmpeg", "-i", "pipe:0", "-bsf:a", "aac_adtstoasc", "-c", "copy", "-movflags", "frag_keyframe+empty_moov+default_base_moof", "-f", "mp4", "pipe:1"]
                ffmpeg_proc = subprocess.Popen(
                    ffmpeg_cmd, stdin=proc.stdout, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, preexec_fn=os.setpgrp
                )
                proc.stdout.close()
                source_stdout = ffmpeg_proc.stdout
            else:
                source_stdout = proc.stdout

            filtered_out = threading.Event()
            def log_stderr(p, name):
                if p and p.stderr:
                    try:
                        for line in iter(p.stderr.readline, b''):
                            text = line.decode(errors="replace").strip()
                            if text:
                                if "does not pass filter" in text:
                                    filtered_out.set()
                                logger.info(f"[{name}] {_redact_proxy(text)}")
                    finally:
                        try:
                            p.stderr.close()
                        except Exception:
                            pass

            stderr_thread = threading.Thread(
                target=log_stderr, args=(proc, "yt-dlp"), daemon=True
            )
            stderr_thread.start()
            if ffmpeg_proc:
                threading.Thread(
                    target=log_stderr, args=(ffmpeg_proc, "ffmpeg"), daemon=True
                ).start()

            def _kill_children(reason):
                for child in [ffmpeg_proc, proc]:
                    _terminate_group(child)
                logger.warning(f"Killed stream for {url} ({reason})")

            # Hard cap so a stuck/never-ending source (e.g. a live stream that
            # slips past the filter, or a stalled remote) can never hold a
            # download slot forever and starve other requests.
            watchdog = threading.Timer(FIRST_BYTE_SECONDS, _kill_children, args=("no data before first-byte timeout",))
            watchdog.daemon = True
            watchdog.start()
            try:
                first_chunk = source_stdout.read(65536)
                moov = _moov_size(first_chunk) if first_chunk and is_youtube else 0
                if moov > MOOV_REMUX_BYTES:
                    logger.info(f"Remuxing {url} to fragmented MP4 (moov is {moov / 1048576:.1f} MiB)")
                    ffmpeg_proc = subprocess.Popen(
                        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-c", "copy"] + FRAG_MP4_FLAGS,
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        preexec_fn=os.setpgrp
                    )
                    threading.Thread(target=_pump, args=(first_chunk, proc.stdout, ffmpeg_proc.stdin), daemon=True).start()
                    threading.Thread(target=log_stderr, args=(ffmpeg_proc, "ffmpeg"), daemon=True).start()
                    source_stdout = ffmpeg_proc.stdout
                    # Still under the first-byte watchdog: ffmpeg must take in the whole moov first.
                    first_chunk = source_stdout.read(65536)
                watchdog.cancel()
                if first_chunk:
                    # The slot only guards the expensive extraction/start-up phase. Once
                    # bytes flow, the stream is paced by the Wii's playback, so holding the
                    # slot for the whole viewing starves everyone else.
                    if slot_acquired:
                        _youtube_download_slots.release()
                        slot_acquired = False
                    if MAX_STREAM_SECONDS > 0:
                        watchdog = threading.Timer(MAX_STREAM_SECONDS, _kill_children, args=("max stream duration exceeded",))
                        watchdog.daemon = True
                        watchdog.start()
                    yield first_chunk
                    while True:
                        chunk = source_stdout.read(65536)
                        if not chunk:
                            break
                        yield chunk
                    return
            finally:
                watchdog.cancel()
                try:
                    if source_stdout:
                        source_stdout.close()
                except Exception:
                    pass
                for child in [ffmpeg_proc, proc]:
                    _terminate_group(child)

            stderr_thread.join(timeout=1)
            logger.warning(f"Attempt {attempt+1} produced no data for {url}")
            if filtered_out.is_set():
                logger.warning(f"{url} is live; not retrying")
                break
            if attempt + 1 < max_retries:
                time.sleep(0.3 + random.random() * 0.5)

        logger.warning(f"All {max_retries} attempts failed for {url}")
        if is_youtube:
            with _failed_lock:
                _failed_urls[url] = time.time() + FAIL_CACHE_SECONDS
    finally:
        if slot_acquired:
            _youtube_download_slots.release()

def _terminate_group(child):
    """SIGTERM a child's process group, escalate to SIGKILL, then reap it.

    A disconnected Wii must not leave yt-dlp or its ffmpeg child downloading. The leader
    stays unreaped until escalation so its group ID cannot be reused by another process.
    """
    if child is None:
        return
    if child.poll() is not None:
        return
    try:
        pgid = os.getpgid(child.pid)
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        return

    def escalate():
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
            child.wait()
    threading.Thread(target=escalate, daemon=True).start()

app = Flask(__name__)

ONLINEMEDIA_XML = """<?xml version="1.0" ?>
<file app="WiiMC" version="1.1.1">
  <folder name="YouTube">
    <link name="YouTube - Search" type="search" addr="http://riitube.rc24.xyz/wiimc/?q="/>
    <link name="YouTube - Search a channel" type="search" addr="http://riitube.rc24.xyz/wiimc/?channel="/>
    <link name="YouTube - Most Popular" addr="http://riitube.rc24.xyz/wiimc/"/>
    <link name="YouTube - Trending" addr="http://riitube.rc24.xyz/wiimc/?trending=1"/>
  </folder>
  <folder name="Dailymotion">
    <link name="Dailymotion - Search" type="search" addr="http://riitube.rc24.xyz/wiimc/dailymotion/?q="/>
  </folder>
  <folder name="Radio">
    <folder name="181.fm">
      <folder name="90's Alternative">
        <link name="PLS for WinAMP" addr="http://www.181.fm/stream/pls/181-90salt.pls"/>
        <link name="ASX for wmplayer" addr="http://www.181.fm/stream/asx/181-90salt.asx"/>
      </folder>
      <folder name="90's Country">
        <link name="PLS for WinAMP" addr="http://www.181.fm/stream/pls/181-90scountry.pls"/>
        <link name="ASX for wmplayer" addr="http://www.181.fm/stream/asx/181-90scountry.asx"/>
      </folder>
      <folder name="90's Dance">
        <link name="PLS for WinAMP" addr="http://www.181.fm/stream/pls/181-90sdance.pls"/>
        <link name="ASX for wmplayer" addr="http://www.181.fm/stream/asx/181-90sdance.asx"/>
      </folder>
      <folder name="Awesome 80's">
        <link name="PLS for WinAMP" addr="http://www.181.fm/stream/pls/181-awesome80s.pls"/>
        <link name="ASX for wmplayer" addr="http://www.181.fm/stream/asx/181-awesome80s.asx"/>
      </folder>
      <folder name="Chilled Out">
        <link name="PLS for WinAMP" addr="http://www.181.fm/stream/pls/181-chilledout.pls"/>
        <link name="ASX for wmplayer" addr="http://www.181.fm/stream/asx/181-chilledout.asx"/>
      </folder>
      <folder name="Christmas Mix">
        <link name="PLS for WinAMP" addr="http://www.181.fm/stream/pls/181-xmix.pls"/>
        <link name="ASX for wmplayer" addr="http://www.181.fm/stream/asx/181-xmix.asx"/>
      </folder>
      <folder name="Christmas Rock">
        <link name="PLS for WinAMP" addr="http://www.181.fm/stream/pls/181-xrock.pls"/>
        <link name="ASX for wmplayer" addr="http://www.181.fm/stream/asx/181-xrock.asx"/>
      </folder>
      <folder name="Christmas Smooth Jazz">
        <link name="PLS for WinAMP" addr="http://www.181.fm/stream/pls/181-xsmooth.jazz.pls"/>
        <link name="ASX for wmplayer" addr="http://www.181.fm/stream/asx/181-xsmooth.asx"/>
      </folder>
      <folder name="Classical Guitar">
        <link name="PLS for WinAMP" addr="http://www.181.fm/stream/pls/181-classicalguitar.pls"/>
        <link name="ASX for wmplayer" addr="http://www.181.fm/stream/asx/181-classicalguitar.asx"/>
      </folder>
      <link name="Christmas Blender ASX" addr="http://www.181.fm/stream/asx/181-xblender.asx"/>
      <link name="Christmas Classics ASX" addr="http://www.181.fm/stream/asx/181-xtraditional.asx"/>
      <link name="Christmas Country ASX" addr="http://www.181.fm/stream/asx/181-xcountry.asx"/>
      <link name="Christmas Fun ASX" addr="http://www.181.fm/stream/asx/181-xfun.asx"/>
      <link name="Christmas Gospel ASX" addr="http://www.181.fm/stream/asx/181-xgospel.asx"/>
      <link name="Christmas Highway ASX" addr="http://www.181.fm/stream/asx/181-xhighway.asx"/>
      <link name="Christmas Kids ASX" addr="http://www.181.fm/stream/asx/181-xkids.asx"/>
      <link name="Christmas Oldies ASX" addr="http://www.181.fm/stream/asx/181-xoldies.asx"/>
      <link name="Christmas Soundtracks ASX" addr="http://www.181.fm/stream/asx/181-xsoundtrax.asx"/>
      <link name="Christmas Spirit ASX" addr="http://www.181.fm/stream/asx/181-xspirit.asx"/>
      <link name="Christmas Standards ASX" addr="http://www.181.fm/stream/asx/181-xstandards.asx"/>
      <link name="Christmas Swing ASX" addr="http://www.181.fm/stream/asx/181-xswing.asx"/>
      <link name="Classical Jazz ASX" addr="http://www.181.fm/stream/asx/181-classicaljazz.asx"/>
      <link name="Classical Music ASX" addr="http://www.181.fm/stream/asx/181-classical.asx"/>
    </folder>
  </folder>
</file>"""
@app.route("/onlinemedia.xml")
def onlinemedia_xml():
    return Response(ONLINEMEDIA_XML, mimetype="application/xml")

# --- Subtitles (contributed by a user, adapted) ---
# Every YouTube video in a PLX list gets "subtitle=<server>/subs/wii/?q=<id>" (players that do not know
# the field ignore it; WiiMC+ adds &lang=xx and loads it). Served as SRT: the old MPlayer reads SRT, not WebVTT.
_subs = {}  # (id, lang) -> (time, srt or None)
_subs_lock = threading.Lock()

def vtt_to_srt(vtt):
    """WebVTT (YouTube's) to SRT. YouTube's automatic subtitles say each line
    twice: a cue with the words timed one by one (<00:00:01.234><c> word</c>)
    under the line before, then a 10 ms cue with the two lines. Kept: each line
    once, from when it starts until the next one."""
    cues = []
    # blocks end at an empty line; YouTube's lines of a single space are text
    blocks = VTT_BLOCK_RE.split(vtt.replace('\r', ''))
    for b in blocks:
        lines = b.strip().split('\n')
        for i, l in enumerate(lines):
            m = VTT_CUE_RE.match(l)
            if m:
                def ms(h, mi, se, f):
                    return ((int(h[:-1]) if h else 0) * 3600 + int(mi) * 60 + int(se)) * 1000 + int(f)
                start, end = ms(*m.group(1, 2, 3, 4)), ms(*m.group(5, 6, 7, 8))
                text = [html.unescape(VTT_TAG_RE.sub('', t)).strip() for t in lines[i + 1:]]
                text = [t for t in text if t]
                if text and end - start > 50:  # the 10 ms repeats out
                    cues.append([start, end, text])
                break
    out, prev = [], []
    for start, end, text in cues:
        new = [t for t in text if t not in prev]  # the line rolled up from before: once
        prev = text
        if not new:
            continue
        if out and out[-1][1] > start:
            out[-1][1] = start  # until the next line
        out.append([start, end, new])

    def ts(v):
        return '%02d:%02d:%02d,%03d' % (v // 3600000, v // 60000 % 60, v // 1000 % 60, v % 1000)
    return ''.join('%d\n%s --> %s\n%s\n\n' % (n, ts(a), ts(b), '\n'.join(t))
                   for n, (a, b, t) in enumerate(out, 1))

def _pick_track(info, lang):
    """The VTT url of the best track: written ones before automatic, the language asked, else English, else any.
    Only the one track is fetched (many at once makes YouTube answer 429)."""
    manual, auto = info.get("subtitles") or {}, info.get("automatic_captions") or {}
    def find(tracks, code):
        for c in tracks:
            if c == code or c.startswith(code + "-"):
                return c
    for tracks in (manual, auto):
        for want in ([lang] if lang else []) + ["en"]:
            c = find(tracks, want)
            if c: return next((f["url"] for f in tracks[c] if f.get("ext") == "vtt"), None)
    c = next(iter(manual), None) or next((k for k in auto if k.endswith("-orig")), None)  # no translated automatic ones
    tracks = manual if c in manual else auto
    return next((f["url"] for f in tracks.get(c, []) if f.get("ext") == "vtt"), None)

def video_subtitles(vid, lang):
    """The SRT of a video's subtitles, or None."""
    key = (vid, lang)
    with _subs_lock:
        kept = _subs.get(key)
    if kept and time.time() - kept[0] < (DIRECT_KEEP if kept[1] else 300):  # "none" is only kept 5 minutes: it may be a hiccup
        return kept[1]
    srt = None
    if not _youtube_download_slots.acquire(timeout=SLOT_WAIT_SECONDS):
        return None
    try:
        for attempt in range(2):
            proxy = get_proxy(force_refresh=attempt > 0)
            opts = {"quiet": True, "no_warnings": True, "skip_download": True, "ignore_no_formats_error": True,
                    "nocheckcertificate": True, "socket_timeout": 15,
                    "extractor_args": {"youtube": {"player_client": ["mweb"] if attempt == 0 else ["mweb", "web_embedded", "android"]},
                                       "youtubepot-bgutilhttp": {"base_url": [POT_PROVIDER_URL]}}}
            if proxy: opts["proxy"] = proxy
            if attempt and os.path.exists(COOKIE_FILE): opts["cookiefile"] = COOKIE_FILE
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False)
                    if not info:
                        break
                    track = _pick_track(info, lang)
                    if not track:
                        logger.info(f"subtitles {vid}: no track (manual {list(info.get('subtitles') or [])[:3]}, automatic {len(info.get('automatic_captions') or {})})")
                        break  # reached YouTube: no subtitles is a real answer
                    with ydl.urlopen(track) as resp:  # yt-dlp's own downloader: proxy, cookies, impersonation
                        vtt = resp.read(5 * 1024 * 1024)
                srt = vtt_to_srt(vtt.decode("utf-8", "replace")) or None
                logger.info(f"subtitles {vid}: {len(vtt)} bytes of VTT, {len(srt or '')} of SRT (attempt {attempt+1})")
                if srt: break  # an empty answer is retried once with the other client and the cookies
            except Exception as e:
                logger.warning(f"subtitles {vid} (attempt {attempt+1}/2): {_err(e)[:150]}")
    finally:
        _youtube_download_slots.release()
    with _subs_lock:
        now = time.time()
        if len(_subs) > 500:
            for k in [k for k, (ts, val) in _subs.items() if now - ts >= (DIRECT_KEEP if val else 300)]:
                _subs.pop(k, None)
            if len(_subs) > 500:
                oldest = sorted(_subs.items(), key=lambda kv: kv[1][0])[:len(_subs) - 250]
                for k, _ in oldest:
                    _subs.pop(k, None)
        _subs[key] = (now, srt)
    return srt

@app.route("/subs/wii/")
def subs_wii():
    vid, lang = request.args.get("q", ""), request.args.get("lang", "")[:8]
    if not VIDEO_ID_RE.fullmatch(vid) or not LANG_RE.fullmatch(lang):
        return Response(status=400)
    try:
        srt = video_subtitles(vid, lang)
    except Exception as e:
        logger.warning(f"subtitles {vid}: {_redact_proxy(e)}")
        srt = None
    logger.info(f"subtitles {vid} ({lang or 'any'}): {len(srt) if srt else 'none'}")
    if not srt: return Response(status=404)
    return Response(srt, mimetype="text/plain", content_type="text/plain;charset=UTF-8")  # .srt: old servers send this

# --- Seekable YouTube video (contributed by a user, adapted) ---
# yt-dlp only resolves the address of the video's own MP4 (format 18, or another MP4 with sound and
# picture in one file); it is then served as a normal file (Content-Length, Accept-Ranges, 206), each
# Range asked to googlevideo, so the Wii can seek past what has been downloaded. Anything that does
# not fit (live, DASH/HLS, no ranges, big moov, errors) falls back to stream_video as before.
DIRECT_FORMAT = "18/best[ext=mp4][height<=480][vcodec!=none][acodec!=none]/best[ext=mp4][vcodec!=none][acodec!=none]"
DIRECT_KEEP = 3 * 3600      # googlevideo addresses last about 6 hours
DIRECT_FAIL_KEEP = 60       # a video that cannot be served this way is not retried for a minute
_direct = {}                # video id -> (time, url, headers, size, proxy) or (time, None)
_direct_lock = threading.Lock()

def _proxies(proxy):
    return {"http": proxy, "https": proxy} if proxy else None

class _VLock:
    __slots__ = ("lock", "__weakref__")
    def __init__(self):
        self.lock = threading.Lock()
_vid_locks = weakref.WeakValueDictionary()  # an entry lives only while some caller holds it

def _vid_lock(vid):
    with _direct_lock:
        vl = _vid_locks.get(vid)
        if vl is None:
            vl = _VLock()
            _vid_locks[vid] = vl
    return vl

def _direct_fresh(vid, since=None):
    """(True, answer) when the cache holds a usable answer; with since, only one stored after it."""
    with _direct_lock:
        kept = _direct.get(vid)
    if kept and (kept[0] >= since if since is not None
                 else time.time() - kept[0] < (DIRECT_KEEP if kept[1] else DIRECT_FAIL_KEEP)):
        return True, (kept[1:] if kept[1] else None)
    return False, None

def resolve_direct(vid, again=False):
    """(url, headers, size, proxy) of the video's MP4, or None to stream as before.
    One resolve per video at a time: a click while the video is being pre-warmed, or the
    Wii's parallel requests, wait for it and share the answer."""
    started = time.time()
    hit, got = _direct_fresh(vid, started if again else None)
    if hit:
        return got
    vl = _vid_lock(vid)
    with vl.lock:
        hit, got = _direct_fresh(vid, started if again else None)
        if hit:
            return got
        return _resolve_direct_fetch(vid)

def _resolve_direct_fetch(vid):
    if not _youtube_download_slots.acquire(timeout=SLOT_WAIT_SECONDS):
        return None
    try:
        result = None
        for attempt in range(2):
            proxy = get_proxy(force_refresh=attempt > 0)
            opts = {"quiet": True, "no_warnings": True, "format": DIRECT_FORMAT, "skip_download": True,
                    "nocheckcertificate": True, "socket_timeout": 15,
                    "extractor_args": {"youtube": {"player_client": ["mweb", "web_embedded", "android"],
                                                   "skip": ["hls", "dash", "translated_subs"]},
                                       "youtubepot-bgutilhttp": {"base_url": [POT_PROVIDER_URL]}}}
            if proxy: opts["proxy"] = proxy
            if attempt and os.path.exists(COOKIE_FILE): opts["cookiefile"] = COOKIE_FILE
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False)
                if not info or info.get("is_live"):
                    break  # a live: stream as before
                if not info.get("url") or info.get("protocol", "https") not in ("http", "https"):
                    # a format in pieces from this client set: the wider second attempt usually finds the plain MP4
                    logger.info(f"direct {vid} (attempt {attempt+1}/2): no plain MP4 (format {info.get('format_id')}, protocol {info.get('protocol')})")
                    continue
                url, headers = info["url"], dict(info.get("http_headers") or {})
                # the first 64 KB give the total size (Content-Range) and the moov box
                probe = max(65536, WARM_PREFIX_BYTES)  # also the video's cached first bytes, see _prefix_put
                with _http_session().get(url, headers={**headers, "Range": f"bytes=0-{probe - 1}"}, proxies=_proxies(proxy),
                                         stream=True, timeout=30) as r:  # streamed: a 200 would be the whole video
                    cr = r.headers.get("Content-Range", "")
                    total_str = cr.rsplit("/", 1)[1].strip() if "/" in cr else ""
                    if r.status_code != 206 or not total_str.isdigit():
                        logger.info(f"direct {vid} (attempt {attempt+1}/2): no byte ranges (HTTP {r.status_code})")
                        continue
                    if _moov_size(r.content) > MOOV_REMUX_BYTES:
                        logger.info(f"direct {vid}: index too big, streaming with remux")
                        break  # big index: stream_video remuxes it to fragmented MP4
                    total = int(total_str)
                    result = (url, headers, total, proxy)
                    if WARM_PREFIX_BYTES and len(r.content) >= min(WARM_PREFIX_BYTES, total):
                        _prefix_put(vid, r.content[:WARM_PREFIX_BYTES])
                    break
            except Exception as e:
                logger.warning(f"direct {vid} (attempt {attempt+1}/2): {_err(e)[:150]}")
    finally:
        _youtube_download_slots.release()
    with _direct_lock:
        now = time.time()
        if len(_direct) > 500:
            for k in [k for k, v in _direct.items() if now - v[0] >= (DIRECT_KEEP if v[1] else DIRECT_FAIL_KEEP)]:
                _direct.pop(k, None)
            if len(_direct) > 500:
                oldest = sorted(_direct.items(), key=lambda kv: kv[1][0])[:len(_direct) - 250]
                for k, _ in oldest:
                    _direct.pop(k, None)
        _direct[vid] = (now,) + result if result else (now, None)
    return result

def parse_range(value, size):
    """(first, last) of a "bytes=a-b" / "bytes=a-" / "bytes=-n" header; None if unusable."""
    if size <= 0:
        return None
    try:
        unit, spec = value.split("=", 1)
        if unit.strip() != "bytes" or "," in spec: return None
        a, b = spec.strip().split("-", 1)
        if a == "":
            n = int(b)
            return (max(0, size - n), size - 1) if n > 0 else None
        first, last = int(a), (int(b) if b else size - 1)
        if first >= size or last < first: return None
        return first, min(last, size - 1)
    except ValueError:
        return None

def _open_upstream(vid, got, first, last, session=None):
    """An open (streaming) googlevideo response for bytes first-last, or None."""
    url, headers, size, proxy = got
    getter = session or _http_session()
    up = None
    for attempt in range(2):
        try:
            up = getter.get(url, headers={**headers, "Range": f"bytes={first}-{last}"}, proxies=_proxies(proxy), stream=True, timeout=30)
        except Exception as e:
            logger.warning(f"direct {vid}: source error {_redact_proxy(e)}")
            return None
        if up.status_code in (200, 206): break
        up.close()
        if up.status_code == 403 and attempt == 0:  # the address expired: ask again
            got = resolve_direct(vid, again=True)
            # A different size is a different file: its bytes cannot continue a response
            # (or a cached prefix) whose length was announced from the old one.
            if not got or got[2] != size: return None
            url, headers, size, proxy = got
            continue
        logger.warning(f"direct {vid}: source answered {up.status_code}")
        return None
    if up.status_code != 206 and (first or last != size - 1):
        up.close()
        return None  # the source ignored the range: do not send wrong bytes
    return up

RESUME_TRIES = 5                    # reconnects in a row before a dropped video is given up
RESUME_PROGRESS_BYTES = 1024 * 1024  # a connection that gave this much starts the count again

def _relay(vid, got, up, first, last):
    """Yield bytes first-last from `up` (None: it could not be opened); if the source drops mid-body,
    ask for the rest and carry on, until RESUME_TRIES reconnects in a row bring next to nothing."""
    pos, size, tries = first, got[2], 0
    error = requests.ConnectionError("source not available")
    try:
        while True:
            start = pos
            if up is not None:
                try:
                    for chunk in up.iter_content(65536):
                        pos += len(chunk)
                        yield chunk
                    error = requests.ConnectionError("source ended early")
                except requests.RequestException as e:
                    error = e
                up.close()
                up = None
                if pos > last:
                    return
                logger.warning(f"direct {vid}: source dropped at byte {pos}: {_redact_proxy(error)}")
            if pos - start >= RESUME_PROGRESS_BYTES:
                tries = 0
            # Use the address if it was renewed since. None, or another size (another file): no use asking.
            hit, kept = _direct_fresh(vid)
            if tries >= RESUME_TRIES or (hit and (not kept or kept[2] != size)):
                logger.warning(f"direct {vid}: gave up at byte {pos} of {last} after {tries} reconnects")
                got = kept = chunk = None  # Sentry sends local variables: keep the proxy's password out
                sentry_sdk.capture_exception(error)
                return
            got = kept or got
            if tries:
                time.sleep(min(4, 0.25 * 2 ** tries))
            tries += 1
            try:
                up = _open_upstream(vid, got, pos, last, session=requests)
            except Exception as e:
                logger.warning(f"direct {vid}: could not reconnect: {_err(e)}")
    finally:
        if up is not None:
            up.close()

def _serve_prefixed(vid, got, pre, first, last, status, out):
    """Send the cached first bytes at once and ask googlevideo for the rest meanwhile, so its
    ~1 s tunnel set-up through the proxy overlaps with sending the cached part."""
    head = pre[first:last + 1]  # the slice stops at the end of the cache
    logger.info(f"direct {vid}: bytes {first}-{last} (first {len(head)} from cache)")
    if last < len(pre):
        return Response(head, status=status, headers=out)
    done, lock = threading.Event(), threading.Lock()
    state = {"up": None, "closed": False}
    def opener():
        up = None
        try:
            up = _open_upstream(vid, got, len(pre), last, session=requests)
        except Exception as e:
            logger.warning(f"direct {vid}: background source error {_err(e)}")
        with lock:
            if state["closed"] and up is not None:  # the client left before it opened
                up.close()
                up = None
            state["up"] = up
        done.set()
    threading.Thread(target=opener, daemon=True).start()
    def body():
        try:
            for i in range(0, len(head), 65536):
                yield head[i:i + 65536]
            if not done.wait(35):
                logger.warning(f"direct {vid}: timed out waiting for background source")
                return
            with lock:
                up = state["up"]
            if up is None:
                logger.warning(f"direct {vid}: source not available after the cached part, trying again")
            yield from _relay(vid, got, up, len(pre), last)
        finally:
            with lock:
                state["closed"] = True
                up = state["up"]
            if up is not None:
                up.close()
    return Response(stream_with_context(body()), status=status, headers=out)

def serve_direct(vid):
    """A Response with the video's bytes (honouring Range), or None to stream as before."""
    try:
        got = resolve_direct(vid)
    except Exception as e:
        logger.warning(f"direct {vid}: {_redact_proxy(e)}")
        return None
    if not got: return None
    url, headers, size, proxy = got
    rng = request.headers.get("Range")
    part = parse_range(rng, size) if rng else None
    if rng and not part:
        return Response(status=416, headers={"Content-Range": f"bytes */{size}"})
    first, last = part or (0, size - 1)
    out = {"Content-Type": "application/octet-stream", "Accept-Ranges": "bytes", "Content-Length": str(last - first + 1)}
    if part: out["Content-Range"] = f"bytes {first}-{last}/{size}"
    status = 206 if part else 200
    if request.method == "HEAD":
        return Response(status=status, headers=out)
    pre = _prefix_get(vid) if WARM_PREFIX_BYTES else None
    if pre and first < len(pre):
        return _serve_prefixed(vid, got, pre, first, last, status, out)
    up = _open_upstream(vid, got, first, last)
    if up is None:
        return None
    logger.info(f"direct {vid}: bytes {first}-{last} of {size}")
    def body():
        yield from _relay(vid, got, up, first, last)
    return Response(stream_with_context(body()), status=status, headers=out)

# --- Pre-warm: resolve the top search results in the background so a click is a cache hit ---
WARM_TOP_N = max(0, int(os.getenv("WARM_TOP_N", 5)))       # 0 turns pre-warming off
WARM_WORKERS = max(1, int(os.getenv("WARM_WORKERS", 2)))
_warm_q = queue.Queue(maxsize=12)
_warm_seen, _warm_lock = {}, threading.Lock()

def _prewarm(ids):
    now = time.time()
    for vid in ids[:WARM_TOP_N]:
        hit, got = _direct_fresh(vid)
        if hit and (got is None or not WARM_PREFIX_BYTES or _prefix_get(vid) is not None):
            continue  # already ready, or known not to be served directly
        if _recently_failed(f"https://www.youtube.com/watch?v={vid}"):
            continue
        with _warm_lock:
            if now - _warm_seen.get(vid, 0) < 120:
                continue
            _warm_seen[vid] = now
            if len(_warm_seen) > 500:
                for k in [k for k, t in _warm_seen.items() if now - t >= 120]:
                    _warm_seen.pop(k, None)
        try:
            _warm_q.put_nowait(vid)
        except queue.Full:
            with _warm_lock:
                _warm_seen.pop(vid, None)  # never queued: the next search may try it again
            return

WARM_PREFIX_BYTES = max(0, int(os.getenv("WARM_PREFIX_BYTES", 1024 * 1024)))  # first bytes kept per warmed video; 0 = off
WARM_PREFIX_MAX = max(1, int(os.getenv("WARM_PREFIX_MAX", 40)))                # videos kept (about 40 MB)
_prefix = collections.OrderedDict()  # video id -> (time, first bytes)
_prefix_lock = threading.Lock()

def _prefix_get(vid):
    with _prefix_lock:
        kept = _prefix.get(vid)
        if kept and time.time() - kept[0] < DIRECT_KEEP:
            _prefix.move_to_end(vid)
            return kept[1]
        _prefix.pop(vid, None)
    return None

def _prefix_put(vid, data):
    with _prefix_lock:
        _prefix[vid] = (time.time(), data)
        _prefix.move_to_end(vid)
        while len(_prefix) > WARM_PREFIX_MAX:
            _prefix.popitem(last=False)

def _warm_prefix(vid, got):
    url, headers, size, proxy = got
    n = min(WARM_PREFIX_BYTES, size)
    t = time.monotonic()
    with _http_session().get(url, headers={**headers, "Range": f"bytes=0-{n - 1}"}, proxies=_proxies(proxy),
                             stream=True, timeout=30) as r:
        if r.status_code != 206 or len(r.content) != n:
            return
        data = r.content
    _prefix_put(vid, data)
    logger.info(f"warm {vid}: first {n // 1024} KB cached in {time.monotonic() - t:.1f}s")

def _warm_worker():
    while True:
        vid = _warm_q.get()
        try:
            if not _has_headroom():
                continue  # busy container: real plays come first
            t = time.monotonic()
            got = resolve_direct(vid)
            logger.info(f"warm {vid}: {'ready' if got else 'not direct'} in {time.monotonic() - t:.1f}s")
            if got and WARM_PREFIX_BYTES and _prefix_get(vid) is None:
                _warm_prefix(vid, got)
        except Exception as e:
            logger.warning(f"warm {vid}: {_err(e)[:120]}")

def start_warm_workers():
    if WARM_TOP_N:
        for _ in range(WARM_WORKERS):
            threading.Thread(target=_warm_worker, daemon=True).start()

@app.route("/video/wii/")
def video_wii():
    q, site = request.args.get("q", "").strip(), request.args.get("site", "youtube")
    if site == "youtube":
        if not VIDEO_ID_RE.fullmatch(q):
            return Response(status=400)
        resp = serve_direct(q)
        if resp is not None:
            return resp
        url = f"https://www.youtube.com/watch?v={q}"
    elif site in ("vimeo", "dailymotion"):
        if not ALT_SITE_ID_RE.fullmatch(q):
            return Response(status=400)
        url = f"https://player.vimeo.com/video/{q}" if site == "vimeo" else f"https://www.dailymotion.com/video/{q}"
    else:
        return Response(status=400)
    return Response(stream_with_context(stream_video(url)), mimetype="application/octet-stream")

def _err(e):
    """First line of an exception message with proxy credentials masked."""
    msg = (str(e).splitlines() or [type(e).__name__])[0]
    return _redact_proxy(msg)

def _plx_entry(kind, name, url, thumb=None, duration=None):
    lines = ["", f"type={kind}", "name=" + _single_line(name), f"URL={url}"]
    if thumb:
        lines.append(f"thumb={_single_line(thumb)}")
    if duration:
        lines.append(f"duration={duration}")
    if kind == "video" and "q=" in url and "site=" not in url:  # subtitles are YouTube-only
        lines.append(f"subtitle={request.host_url}subs/wii/?q={url.rsplit('q=', 1)[1]}")
    return lines

# --- YouTube channels (contributed by a user, adapted to RiiTube's yt-dlp setup) ---
CHANNELS_IN_SEARCH = 2
_channel_cache = collections.OrderedDict()
_channel_lock = threading.Lock()

def _flat(url, items):
    """yt-dlp flat extraction with the same proxy and PO-token setup as the search."""
    opts = {'quiet': True, 'no_warnings': True, 'extract_flat': 'in_playlist', 'playlist_items': items,
            'skip_download': True, 'nocheckcertificate': True, 'socket_timeout': 15, 'extractor_retries': 1,
            'extractor_args': {'youtube': {'player_client': ['mweb', 'web_embedded', 'android']},
                               'youtubepot-bgutilhttp': {'base_url': [POT_PROVIDER_URL]}}}
    proxy = get_proxy()
    if proxy: opts['proxy'] = proxy
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)

def _channel_search(query, items):
    return _flat("https://www.youtube.com/results?search_query=%s&sp=EgIQAg%%253D%%253D" % urllib.parse.quote_plus(query), items)

def find_channel(name):
    """Channel page URL for what the user typed (@handle, UC id, URL or a name); None if not found."""
    name = name.strip()
    if not name: return None
    if name.startswith(("http://", "https://")):
        parsed = urllib.parse.urlsplit(name)
        if parsed.scheme in ("http", "https") and parsed.netloc in ("youtube.com", "www.youtube.com"):
            path = CHANNEL_TAB_SUFFIX_RE.sub("", parsed.path.rstrip("/"))
            if path:
                return f"https://www.youtube.com{path}"
        return None
    if name.startswith("@"): return "https://www.youtube.com/" + urllib.parse.quote(name, safe="@")
    if CHANNEL_ID_RE.fullmatch(name): return "https://www.youtube.com/channel/" + name
    key = name.lower()
    with _channel_lock:
        if key in _channel_cache:
            _channel_cache.move_to_end(key)
            return _channel_cache[key]
    entries = [e for e in (_channel_search(name, "1") or {}).get("entries") or [] if e]
    resolved = entries[0].get("url") if entries else None
    if not resolved:
        return None  # not cached: an empty answer may be a YouTube hiccup
    with _channel_lock:
        _channel_cache[key] = resolved
        _channel_cache.move_to_end(key)
        while len(_channel_cache) > 500:
            _channel_cache.popitem(last=False)
    return resolved

def search_channels(query, n):
    """First n channels YouTube finds for the words: [(name, channel id)]."""
    found = []
    for e in (_channel_search(query, "1-%d" % n) or {}).get("entries") or []:
        if not e: continue
        cid, title = e.get("channel_id") or e.get("id"), e.get("title") or e.get("channel")
        if title and isinstance(cid, str) and CHANNEL_ID_RE.fullmatch(cid):
            found.append((title, cid))
    return found[:n]

def channel_page(name, page):
    """PLX of one page (20) of a channel's videos, newest first."""
    q = urllib.parse.quote_plus(name)
    def url(p): return f"{request.host_url}wiimc/?channel={q}&page={p}"
    channel = find_channel(name)
    videos, title, more = [], name, False
    if channel:
        first = (page - 1) * SEARCH_PAGE_SIZE + 1
        # one extra entry tells whether a next page exists
        info = _flat(channel + "/videos", "%d-%d" % (first, first + SEARCH_PAGE_SIZE)) or {}
        title = info.get("channel") or info.get("uploader") or name
        entries = list(info.get("entries") or [])
        more = len(entries) > SEARCH_PAGE_SIZE
        videos = [e for e in entries[:SEARCH_PAGE_SIZE] if e and isinstance(e.get("id"), str) and VIDEO_ID_RE.fullmatch(e["id"])]
    playlist = ["version=1", f"title={_single_line(title)} - page {page}" if channel else f"title=Channel not found: {_single_line(name)}"]
    if page > 1:
        playlist += _plx_entry("playlist", f"Previous page ({page - 1})", url(page - 1))
    for e in videos:
        d = e.get("duration")
        playlist += _plx_entry("video", e.get("title") or e["id"], f"{request.host_url}video/wii/?q={e['id']}",
                               f"http://i.ytimg.com/vi/{e['id']}/mqdefault.jpg", int(d) if isinstance(d, (int, float)) else None)
    if more and page < MAX_PAGE:
        playlist += _plx_entry("playlist", f"Next page ({page + 1})", url(page + 1))
    playlist += _plx_entry("search", "New search", f"{request.host_url}wiimc/?channel=")
    return Response("\n".join(playlist) + "\n", mimetype="text/plain", content_type="text/plain;charset=UTF-8")

@app.route("/wiimc/dailymotion/")
def wiimc_dailymotion():
    """Dailymotion search as PLX, from its public API (no key needed)."""
    q = request.args.get("q", "").strip()
    page = _parse_page(request.args.get("page", "1"))
    def url(p): return f"{request.host_url}wiimc/dailymotion/?" + urllib.parse.urlencode({"q": q, "page": p})
    playlist = ["version=1", f"title=Dailymotion search - page {page}"]
    if q:
        try:
            with _http_session().get("https://api.dailymotion.com/videos", timeout=15, params={
                "search": q, "page": page, "limit": SEARCH_PAGE_SIZE, "fields": "id,title,duration,thumbnail_240_url"}) as r:
                r.raise_for_status()
                data = r.json()
        except Exception as e:
            logger.warning(f"dailymotion search {q!r}: {_err(e)}")
            return Response("\n".join(playlist + _plx_entry("playlist", "Search failed - select to retry", url(page))
                                      + _plx_entry("search", "New search", f"{request.host_url}wiimc/dailymotion/?q=")) + "\n",
                            mimetype="text/plain", content_type="text/plain;charset=UTF-8")
        if page > 1:
            playlist += _plx_entry("playlist", f"Previous page ({page - 1})", url(page - 1))
        for v in data.get("list") or []:
            if isinstance(v.get("id"), str) and DM_ID_RE.fullmatch(v["id"]):
                d = v.get("duration")
                playlist += _plx_entry("video", v.get("title") or v["id"], f"{request.host_url}video/wii/?q={v['id']}&site=dailymotion",
                                       (v.get("thumbnail_240_url") or "").replace("https://", "http://") or None,
                                       int(d) if isinstance(d, (int, float)) else None)
        if data.get("has_more") and page < MAX_PAGE:
            playlist += _plx_entry("playlist", f"Next page ({page + 1})", url(page + 1))
    playlist += _plx_entry("search", "New search", f"{request.host_url}wiimc/dailymotion/?q=")
    return Response("\n".join(playlist) + "\n", mimetype="text/plain", content_type="text/plain;charset=UTF-8")

@app.route("/wiimc/")
def wiimc_youtube():
    if "channel" in request.args:
        page = _parse_page(request.args.get("page", "1"))
        try:
            return channel_page(request.args["channel"], page)
        except Exception as e:
            logger.warning(f"channel {request.args['channel']!r}: {_redact_proxy(e)}")
            return Response("version=1\ntitle=Error: Channel lookup failed\n\ntype=search\nname=New search\nURL=%swiimc/?channel=\n" % request.host_url,
                            mimetype="text/plain", content_type="text/plain;charset=UTF-8")
    return _wiimc_search_or_list()

def _wiimc_search_or_list():
    q = request.args.get("q")
    searching = q is not None
    trending = "trending" in request.args
    page = _parse_page(request.args.get("page", "1"))
    results = []
    fetch_failed = False
    channels, ch_thread = [], None
    if q and page == 1:
        def _get_channels():
            try: channels.extend(search_channels(q, CHANNELS_IN_SEARCH))
            except Exception as e: logger.warning(f"channels for {q!r}: {_redact_proxy(e)}")
        ch_thread = threading.Thread(target=_get_channels, daemon=True)
        ch_thread.start()

    def search_url(number):
        return f"{request.host_url}wiimc/?" + urllib.parse.urlencode({"q": q, "page": number})

    if searching and q:
        search_query = f"ytsearch{page * SEARCH_PAGE_SIZE}:{q}"
        items = f"{(page - 1) * SEARCH_PAGE_SIZE + 1}:{page * SEARCH_PAGE_SIZE}"
    elif trending:
        search_query = "https://www.youtube.com/results?search_query=-dummy&sp=CAMSBAgDEAE%253D"
        items = "1:25"
    else:
        search_query = "https://www.youtube.com/results?search_query=-dummy&sp=CAASBAgDEAE%253D"
        items = "1:25"
    searching = searching and bool(q)

    max_retries = 3
    for attempt in range(max_retries):
        proxy = get_proxy(force_refresh=attempt > 0)  # a retry must not reuse the host that just failed
        try:
            ydl_opts = {
                'quiet': True, 'extract_flat': True, 'playlist_items': items,
                'skip_download': True, 'nocheckcertificate': True, 'socket_timeout': 15,
                'extractor_retries': 1,
            }
            
            if proxy: ydl_opts['proxy'] = proxy

            ydl_opts['extractor_args'] = {
                'youtube': {'player_client': ['mweb', 'web_embedded', 'android']},
                'youtubepot-bgutilhttp': {'base_url': [POT_PROVIDER_URL]},
            }

            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                res = ydl.extract_info(search_query, download=False)
                
            if res and res.get('entries'):
                for item in res['entries'][:25]:
                    if item: results.append({'videoId': item.get('id'), 'title': item.get('title', 'Unknown Video'), 'duration': int(item['duration']) if isinstance(item.get('duration'), (int, float)) else None})
            break
        except Exception as e:
            logger.warning(f"yt-dlp search error (attempt {attempt+1}/{max_retries}): {_redact_proxy(e)}")
            if attempt == max_retries - 1:
                if not searching:
                    return Response("Search error", status=500)
                fetch_failed = True
                break
            time.sleep(0.5)

    # Only well-formed video IDs reach playback and thumbnail URLs.
    results = [r for r in results if isinstance(r.get("videoId"), str) and VIDEO_ID_RE.fullmatch(r["videoId"])]
    if results and WARM_TOP_N:
        _prewarm([r["videoId"] for r in results])

    if not searching:
        playlist = ["#EXTM3U"]
        for entry in results:
            video_id = entry["videoId"]
            safe_title = " ".join(str(entry.get("title") or "Unknown Video").splitlines())
            playlist.append(f'#EXTINF:{entry.get("duration") or -1}="http://i.ytimg.com/vi/{video_id}/mqdefault.jpg",{safe_title}')
            playlist.append(f'{request.host_url}video/wii/?q={video_id}')
        return Response("\n".join(playlist) + "\n", mimetype="text/plain", content_type="text/plain;charset=UTF-8")

    # Search results use WiiMC's PLX format so page links open as playlists.
    # YouTube gives no total page count: a nonempty page offers the next one.
    playlist = ["version=1", f"title=YouTube search - page {page}"]
    if ch_thread:
        ch_thread.join(timeout=10)
        for name, cid in list(channels):
            playlist += _plx_entry("playlist", f"Channel: {name}", f"{request.host_url}wiimc/?channel={cid}")
    if page > 1:
        playlist += _plx_entry("playlist", f"Previous page ({page - 1})", search_url(page - 1))
    for entry in results:
        video_id = entry["videoId"]
        playlist += _plx_entry("video", entry.get("title") or "Unknown Video",
                               f"{request.host_url}video/wii/?q={video_id}",
                               f"http://i.ytimg.com/vi/{video_id}/mqdefault.jpg", entry.get("duration"))
    if fetch_failed:
        playlist += _plx_entry("playlist", "Search failed - select to retry", search_url(page))
    elif results and page < MAX_PAGE:
        playlist += _plx_entry("playlist", f"Next page ({page + 1})", search_url(page + 1))
    elif page > 1:
        playlist += _plx_entry("playlist", "No more results - back to first page", search_url(1))
    playlist += _plx_entry("search", "New search", f"{request.host_url}wiimc/?q=")
    return Response("\n".join(playlist) + "\n", mimetype="text/plain", content_type="text/plain;charset=UTF-8")

def start_pot_provider():
    parsed = urllib.parse.urlsplit(POT_PROVIDER_URL)
    if parsed.hostname not in ("127.0.0.1", "localhost", "::1", None):
        return
    pot_dir = os.getenv("POT_PROVIDER_DIR", "/root/projects/bgutil-ytdlp-pot-provider/server")
    pot_main = os.path.join(pot_dir, "src", "main.ts")
    pot_port = str(parsed.port or 4416)
    if os.path.exists("/usr/local/bin/deno") and os.path.exists(pot_main):
        subprocess.Popen(["/usr/local/bin/deno", "run", "-A", pot_main, "--port", pot_port], cwd=pot_dir, stdout=subprocess.DEVNULL)

def _saved_cookies(path):
    """Unexpired cookies from a Netscape cookie file, in the form Playwright's add_cookies takes.
    A refresh starts from these, so the signed-in session survives it."""
    out = []
    now = time.time()
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.rstrip("\r\n")
                http_only = line.startswith("#HttpOnly_")  # yt-dlp marks HttpOnly cookies this way
                if line.startswith("#") and not http_only:
                    continue
                parts = line.split("\t")
                if len(parts) != 7 or not parts[5]:
                    continue
                exp = int(parts[4]) if parts[4].lstrip("-").isdigit() else 0
                if 0 < exp < now:
                    continue
                cookie = {
                    "name": parts[5], "value": parts[6],
                    "domain": parts[0][len("#HttpOnly_"):] if http_only else parts[0],
                    "path": parts[2] or "/", "secure": parts[3] == "TRUE", "httpOnly": http_only,
                }
                if exp > 0:
                    cookie["expires"] = exp
                out.append(cookie)
    except OSError:
        pass
    return out

async def refresh_cookies_async():
    from playwright.async_api import async_playwright
    def _clean_cookie_field(v):
        return str(v).replace("\r", "").replace("\n", "").replace("\t", "")
    async with async_playwright() as p:
        proxy_url = get_proxy()
        launch_args = {"headless": True}
        if proxy_url:
            parsed = urllib.parse.urlsplit(proxy_url)
            server = f"{parsed.scheme}://{parsed.hostname}"
            if parsed.port:
                server += f":{parsed.port}"
            proxy_cfg = {"server": server}
            if parsed.username is not None:
                proxy_cfg["username"] = urllib.parse.unquote(parsed.username)
            if parsed.password is not None:
                proxy_cfg["password"] = urllib.parse.unquote(parsed.password)
            launch_args["proxy"] = proxy_cfg
        browser = await p.chromium.launch(**launch_args)
        async def refresh(url, f):
            ctx = await browser.new_context(user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
            # Seed the saved cookies first: a guest-only jar would overwrite the signed-in session in the file.
            seeded = 0
            for ck in _saved_cookies(f):
                try:
                    await ctx.add_cookies([ck])
                    seeded += 1
                except Exception:
                    pass  # one bad line must not drop the rest
            logger.info(f"Seeded {seeded} saved cookies from {f}")
            page = await ctx.new_page()
            try:
                logger.info(f"Refreshing cookies for {url}...")
                await page.goto(url, wait_until="networkidle", timeout=90000)
                await asyncio.sleep(10)
                cookies = await ctx.cookies()
                cookie_dir = os.path.dirname(os.path.abspath(f))
                if cookie_dir:
                    os.makedirs(cookie_dir, exist_ok=True)
                tmp_f = f"{f}.tmp"
                try:
                    fd = os.open(tmp_f, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "w") as f_obj:
                        f_obj.write("# Netscape HTTP Cookie File\n")
                        for c in cookies:
                            raw_exp = c.get("expires")
                            exp = int(raw_exp) if isinstance(raw_exp, (int, float)) and raw_exp > 0 else 0
                            domain = _clean_cookie_field(c.get("domain", ""))
                            is_domain = "TRUE" if domain.startswith(".") else "FALSE"
                            path = _clean_cookie_field(c.get("path", ""))
                            secure = "TRUE" if c.get("secure", False) else "FALSE"
                            name = _clean_cookie_field(c.get("name", ""))
                            value = _clean_cookie_field(c.get("value", ""))
                            f_obj.write(f"{domain}\t{is_domain}\t{path}\t{secure}\t{exp}\t{name}\t{value}\n")
                    os.replace(tmp_f, f)
                except Exception:
                    try:
                        if os.path.exists(tmp_f):
                            os.remove(tmp_f)
                    except OSError:
                        pass
                    raise
                logger.info(f"Successfully refreshed cookies for {url}")
            except Exception as e: logger.warning(f"Cookie refresh failed for {url}: {_redact_proxy(e)}")
            finally: await ctx.close()
        try:
            await refresh("https://www.youtube.com", COOKIE_FILE)
        finally:
            await browser.close()

def cookie_loop():
    time.sleep(10)
    while True:
        try: asyncio.run(refresh_cookies_async())
        except Exception as e: logger.warning(f"Cookie loop error: {_redact_proxy(e)}")
        time.sleep(43200)

if __name__ == "__main__":
    from waitress import serve
    logger.info(f"Starting RiiTube on port {PORT}...")
    start_pot_provider()
    start_warm_workers()
    threading.Thread(target=cookie_loop, daemon=True).start()
    serve(app, host="0.0.0.0", port=PORT, threads=WAITRESS_THREADS,
          channel_timeout=CHANNEL_TIMEOUT, connection_limit=WAITRESS_THREADS + 100)
