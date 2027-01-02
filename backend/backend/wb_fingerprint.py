"""wb_fingerprint.py —— 统一设备指纹稳定派生模块 (derive_id)

无论是国内版 (copilot.tencent.com / codebuddy.cn) 还是国际版 (www.workbuddy.ai)，
均通过本模块基于账号 UID 和加盐哈希单向派生出固定的伪物理设备特征 (machineId, sessionId, reqId)，
确保每个账号永远来自一台固定的物理设备，且多账号之间天然隔离防风控关联。

形态按 5.8.4 抓包对齐（2026-10-16）：官方客户端的 machineId 取自 OS 硬件 UUID、
sessionId 取自「每进程一个 randomUUID」，两者都是带连字符的 UUID；请求 id 是
32 位无连字符 hex。此前这里输出的是 36 位无连字符 hex 和自造的「前缀-微秒」串，
形态都对不上，本身就是一处「网关特征」。

形态可以照抄，取值范围不行：官方客户端「一个进程 = 一台设备」，而网关是一个
长驻进程同时冒充几十台设备。所以 machineId / sessionId 都必须按账号派生——
照官方那样在进程维度取一次，等于让所有账号共用同一个值，反而把它们关联到
同一台机器上，与「每账号一台设备」的隔离口径自相矛盾。
"""
import hashlib
import time
import uuid


def derive_id(uid: str, salt: str) -> str:
    """由 uid + salt 稳定派生一个带连字符的 UUID 形状设备标识。

    幂等：同一账号每次调用产生相同值，彻底避免随机机器码导致的上游风控。
    版本位与变体位固定成 UUIDv4 的样子——真实客户端的 machineId 就是这个形状。
    """
    seed = f"{salt}:{uid or 'anonymous'}"
    h = hashlib.md5(seed.encode("utf-8")).hexdigest()
    h = h[:12] + "4" + h[13:16] + "a" + h[17:]
    return "%s-%s-%s-%s-%s" % (h[0:8], h[8:12], h[12:16], h[16:20], h[20:32])


def session_id(uid: str) -> str:
    """这一账号的 sessionId。

    官方客户端是「每进程一个 randomUUID」，但网关一个进程要冒充几十台设备，
    照进程维度取值会让所有账号共用同一个 sessionId——那是一条把账号池串起来
    的关联键，也和白名单里的 machineId（按账号派生）自相矛盾。所以这里按账号
    派生：同一账号恒定、账号之间互不相同，等价于「每个账号一个客户端实例」。
    """
    return derive_id(uid, "session")


def generate_request_id(uid: str) -> str:
    """生成 X-Request-ID：32 位无连字符 hex（5.8.4 实测形态）。

    真实客户端的请求 id 与账号无关（每条随机），所以这里不再掺 uid 派生的
    前缀——那反而是一条稳定的「网关特征」。uid 参数保留只为兼容既有调用点。
    """
    return uuid.uuid4().hex


_WINDOWS_OS_VERSIONS = (
    "10.0.19045",
    "10.0.22621",
    "10.0.22631",
    "10.0.26100",
    "10.0.26200",
)
_WINDOWS_HW_PROFILES = (
    (8, 16), (8, 32),
    (12, 16), (12, 32),
    (14, 16), (14, 32),
    (16, 16), (16, 32), (16, 64),
    (20, 24), (20, 32),
    (24, 32),
)
_DARWIN_OS_VERSIONS = (
    "24.1.0",
    "24.2.0",
    "24.3.0",
    "24.4.0",
    "24.5.0",
)
_DARWIN_HW_PROFILES = (
    (8, 16), (10, 16), (10, 24), (12, 24),
    (12, 36), (14, 36), (16, 48), (16, 64),
)
_LINUX_OS_VERSIONS = (
    "6.1.0",
    "6.6.0",
    "6.8.0",
    "6.11.0",
    "6.12.0",
)
_LINUX_HW_PROFILES = (
    (4, 8), (8, 16), (8, 32), (12, 32), (16, 32), (16, 64),
)


def _normalize_os_name(os_name: str) -> str:
    raw = str(os_name or "win32").strip().lower()
    if raw in ("darwin", "macos", "mac", "osx"):
        return "darwin"
    if raw in ("linux", "x11"):
        return "linux"
    return "win32"


def derive_hardware_profile(uid: str, os_name: str = "win32") -> dict:
    """按账号 UID 确定性派生一致的操作系统与硬件规格，避免全池共用同一台机器。"""
    norm_os = _normalize_os_name(os_name)
    digest = hashlib.sha256(f"hw:{norm_os}:{uid or 'anonymous'}".encode("utf-8")).digest()
    if norm_os == "darwin":
        os_versions = _DARWIN_OS_VERSIONS
        hw_profiles = _DARWIN_HW_PROFILES
        arch = "arm64"
    elif norm_os == "linux":
        os_versions = _LINUX_OS_VERSIONS
        hw_profiles = _LINUX_HW_PROFILES
        arch = "x64"
    else:
        os_versions = _WINDOWS_OS_VERSIONS
        hw_profiles = _WINDOWS_HW_PROFILES
        arch = "x64"
    cores, memory_gb = hw_profiles[digest[1] % len(hw_profiles)]
    return {
        "os": norm_os,
        "arch": arch,
        "osVersion": os_versions[digest[0] % len(os_versions)],
        "cpuCores": cores,
        "memorySize": memory_gb,
    }


def _default_desktop_version(norm_os: str, accounts_dir: str = "") -> str:
    try:
        import wb_identity
        if accounts_dir and wb_identity.cn_legacy_279_enabled(accounts_dir, "cn"):
            return wb_identity.LEGACY_279_DESKTOP_VERSION_CN
        if norm_os == "linux":
            return wb_identity.LINUX_DESKTOP_VERSION_CN
        return wb_identity.desktop_version("cn", accounts_dir=accounts_dir or None)
    except Exception:
        return "5.11.8" if norm_os == "linux" else "5.13.2"


def get_desktop_fingerprint(uid: str, nickname: str = "", os_name: str = "win32",
                            version: str = "") -> dict:
    """生成上报事件所需的标准完整桌面端指纹。"""
    now = int(time.time() * 1000)
    hw = derive_hardware_profile(uid, os_name)
    resolved_ver = str(version or "").strip() or _default_desktop_version(hw["os"])
    return {
        "timezone": "Asia/Shanghai",
        "reportDelay": 2000,
        "userId": uid,
        "username": nickname,
        "userNickname": nickname,
        "product": "SaaS",
        "releaseDate": 1789036585355,
        "commit": "5f9692923c93033111c51ad7b003eb80204a9b75",
        "ideName": "WorkBuddy",
        "ideType": "WorkBuddy",
        "ideVersion": resolved_ver,
        "machineId": derive_id(uid, "machine"),
        "sessionId": session_id(uid),
        "extName": "workbuddy-desktop",
        "extVersion": resolved_ver,
        "os": hw["os"],
        "arch": hw["arch"],
        "osVersion": hw["osVersion"],
        "cpuCores": hw["cpuCores"],
        "memorySize": hw["memorySize"],
        "timestamp": now,
        "presentAt": now,
    }
