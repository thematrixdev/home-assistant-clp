from __future__ import annotations

import base64
import datetime
import json
import math
import re
from typing import Any

CONF_DOMAIN = 'clphk'

# HTTP status / CLP error-code classification for token handling.
# Only genuine auth failures clear stored tokens; transient statuses never do.
AUTH_FAILURE_STATUSES = (401, 403)
TRANSIENT_STATUSES = (408, 429)
TOKEN_EXPIRED_CODES = (906, 100001)  # 906: access token expired; 100001: LR access_token error

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def _try_b64_decode(value: str) -> str | None:
    try:
        decoded = base64.b64decode(value, validate=True).decode("utf-8")
    except Exception:
        return None
    if not decoded or any(ord(ch) < 32 for ch in decoded):
        return None
    return decoded


def _extract_allowed_b64_token(raw_value: str) -> str | None:
    """Accept: JSON object with data/token, JSON string, plain UUID, Bearer UUID, or plain base64 string."""
    value = (raw_value or "").strip()
    if not value:
        return None

    try:
        parsed = json.loads(value)
        if isinstance(parsed, dict):
            for k in ("data", "access_token", "accessToken", "act", "refresh_token", "refreshToken", "rct"):
                if parsed.get(k) and isinstance(parsed[k], str):
                    candidate = parsed[k].strip()
                    break
            else:
                return None
        elif isinstance(parsed, str):
            candidate = parsed.strip()
        else:
            return None
    except Exception:
        candidate = value

    candidate = candidate.strip("\"'").strip()
    if candidate.lower().startswith("bearer "):
        candidate = candidate[7:].strip()

    # Plain UUID format directly
    if UUID_RE.match(candidate):
        return candidate

    # Base64 encoded format
    decoded = _try_b64_decode(candidate)
    if decoded:
        dec_clean = decoded.strip("\"'").strip()
        if dec_clean.lower().startswith("bearer "):
            dec_clean = dec_clean[7:].strip()
        if UUID_RE.match(dec_clean):
            return candidate

    return None


def parse_combined_tokens(raw_text: str) -> tuple[str | None, str | None]:
    if not raw_text or not raw_text.strip():
        return None, None
    text = raw_text.strip()
    # Strip trailing browser console variable assignment (e.g. Safari/Chrome `= $2`).
    text = re.sub(r"\s*=\s*\$\d+\s*$", "", text).strip()

    # Unwrap JSON / escaped JSON string literals (up to 2 passes) so
    # direct copies like `"{\"act\":...}" = $2` parse seamlessly.
    for _ in range(2):
        try:
            parsed = json.loads(text)
        except Exception:
            break
        if isinstance(parsed, dict):
            act = parsed.get("act") or parsed.get("access_token") or parsed.get("accessToken")
            rct = parsed.get("rct") or parsed.get("refresh_token") or parsed.get("refreshToken")
            if act and rct:
                return str(act).strip(), str(rct).strip()
            break
        if isinstance(parsed, str):
            text = parsed.strip()
            continue
        break

    act_match = re.search(r'(?:access[_\s-]*token|act)[\s:=]+({[^{}]*}|"[^"]+"|[A-Za-z0-9+/=_-]{30,})', text, re.IGNORECASE)
    rct_match = re.search(r'(?:refresh[_\s-]*token|rct)[\s:=]+({[^{}]*}|"[^"]+"|[A-Za-z0-9+/=_-]{30,})', text, re.IGNORECASE)
    if act_match and rct_match:
        return act_match.group(1).strip(), rct_match.group(1).strip()

    json_objs = re.findall(r'\{[^{}]*"data"[^{}]*\}', text)
    if len(json_objs) >= 2:
        return json_objs[0].strip(), json_objs[1].strip()

    candidates = []
    for line in text.splitlines():
        line_clean = line.strip()
        if not line_clean:
            continue
        token = _extract_allowed_b64_token(line_clean)
        if token:
            candidates.append(token)
    if len(candidates) >= 2:
        return candidates[0], candidates[1]

    return None, None


def is_auth_failure(status, error_code):
    """True when a 4xx response means the credentials are unusable (wipe + stop).

    A bare 401/403 is auth denial. TOKEN_EXPIRED_CODES only reach the wipe path
    after a refresh has already been attempted (or when no refresh token exists),
    i.e. the token is dead and cannot be recovered.
    """
    return status in AUTH_FAILURE_STATUSES or error_code in TOKEN_EXPIRED_CODES


def is_transient(status):
    """True for 4xx statuses that are temporary and must not clear tokens."""
    return status in TRANSIENT_STATUSES


def parse_refresh_tokens(response_json):
    """Extract (access_token, refresh_token, expires_in) from a refresh response.

    Returns None when the body is unusable (not a dict, no "data" dict, or the
    access/refresh token is missing/empty). A well-formed refresh that lacks a
    token is unrecoverable, so the caller treats None as a fatal auth failure
    rather than retrying with a possibly-consumed refresh token. expires_in is
    optional (not used for control flow) and returned as-is, defaulting to None.
    """
    if not isinstance(response_json, dict):
        return None
    data = response_json.get("data")
    if not isinstance(data, dict):
        return None
    access = data.get("access_token")
    refresh = data.get("refresh_token")
    if not access or not refresh:
        return None
    return access, refresh, data.get("expires_in")


def safe_float(value):
    """float(value), or None when value is null/empty/non-numeric.

    CLP returns null for fields like a projection that does not exist yet or an
    account with no current bill; float(None) would raise. None keeps the sensor
    value/attribute as 'unknown' instead of crashing the whole update.
    """
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_datetime(value, fmt):
    """strptime(value, fmt), or None when value is null/empty/unparseable."""
    if not value:
        return None
    try:
        return datetime.datetime.strptime(value, fmt)
    except (TypeError, ValueError):
        return None


DEFAULT_NAME = "CLP"
DEFAULT_TIER_RATES = [0.945, 1.079, 1.237, 1.545, 1.774, 1.878, 1.890]
DEFAULT_TIER_LIMITS = [400.0, 600.0, 800.0, 800.0, 800.0, 800.0]


def parse_comma_floats(value: Any) -> list[float] | None:
    """Parse comma-separated numbers into a list of floats, or None if invalid/empty.

    Supports both English comma ',' and Chinese full-width comma '，'.
    """
    if not value:
        return None
    if isinstance(value, (list, tuple)):
        res = []
        for x in value:
            try:
                val = float(x)
                if math.isfinite(val):
                    res.append(val)
            except (ValueError, TypeError):
                continue
        return res if res else None
    try:
        clean_str = str(value).replace("，", ",")
        parts = []
        for x in clean_str.split(","):
            if x.strip():
                val = float(x.strip())
                if not math.isfinite(val):
                    return None
                parts.append(val)
        return parts if parts else None
    except (ValueError, TypeError):
        return None


def reconcile_tariff_tiers(
    custom_rates: list[float] | None = None,
    custom_limits: list[float] | None = None,
    base_rates: list[float] | None = None,
    base_limits: list[float] | None = None,
) -> tuple[list[float], list[float]]:
    """Reconcile and adapt tier rates and tier limits for any arbitrary number of tiers N.

    Progressive block tariff semantics:
    - N tier rates require N - 1 block boundary limits (tier N is the unbounded top tier).
    - If N == 1, limits is [] (single flat tier).
    - If custom limits are provided with length != N - 1, they are harmonized
      (truncated if too long, or padded from base_limits / last limit if too short).
    - If custom limits are provided without custom rates, the expected tiers N = len(custom_limits) + 1,
      and rates are adapted from base_rates.
    """
    fallback_rates = [
        round(float(r), 4)
        for r in (base_rates or DEFAULT_TIER_RATES)
        if math.isfinite(float(r)) and float(r) > 0
    ] or list(DEFAULT_TIER_RATES)
    fallback_limits = [
        float(lim)
        for lim in (base_limits if base_limits is not None else DEFAULT_TIER_LIMITS)
        if math.isfinite(float(lim)) and float(lim) > 0
    ]
    if base_limits is None and not fallback_limits:
        fallback_limits = list(DEFAULT_TIER_LIMITS)

    user_rates = [
        round(float(r), 4)
        for r in custom_rates
        if math.isfinite(float(r)) and float(r) > 0
    ] if custom_rates else []
    user_limits = [
        float(lim)
        for lim in custom_limits
        if math.isfinite(float(lim)) and float(lim) > 0
    ] if custom_limits else []

    # 1. Determine rates
    if user_rates:
        final_rates = list(user_rates)
    elif user_limits:
        needed_tiers = len(user_limits) + 1
        final_rates = list(fallback_rates[:needed_tiers])
        while len(final_rates) < needed_tiers:
            final_rates.append(fallback_rates[-1] if fallback_rates else 1.890)
    else:
        final_rates = list(fallback_rates)

    n_tiers = len(final_rates)

    # 2. Determine limits (N - 1 limits for N tiers)
    if n_tiers <= 1:
        final_limits = []
    else:
        needed_limits = n_tiers - 1
        if user_limits:
            if len(user_limits) >= needed_limits:
                final_limits = list(user_limits[:needed_limits])
            else:
                final_limits = list(user_limits)
                for i in range(len(user_limits), needed_limits):
                    if i < len(fallback_limits):
                        final_limits.append(fallback_limits[i])
                    else:
                        final_limits.append(fallback_limits[-1] if fallback_limits else 800.0)
        else:
            final_limits = []
            for i in range(needed_limits):
                if i < len(fallback_limits):
                    final_limits.append(fallback_limits[i])
                else:
                    final_limits.append(fallback_limits[-1] if fallback_limits else 800.0)

    return final_rates, final_limits


def calculate_residential_bill(
    kwh: float,
    days: int = 60,
    fuel_cents: float = 39.4,
    special_fuel_rebate_cents: float = 0.0,
    subsidy: float = 0.0,
    custom_fixed_rate: float | None = None,
    tier_limits: list[float] | None = None,
    tier_rates: list[float] | None = None,
) -> dict:
    """Calculate CLP residential electricity bill amount based on official or custom tariff table.

    Adaptive progressive tiers (scaled by days/60 when days not in 55..65):
    - Automatically harmonizes arbitrary N tiers (from CLP official API or custom input).
    """
    kwh = max(0.0, float(kwh or 0.0))
    if custom_fixed_rate is not None and custom_fixed_rate > 0:
        net_dollars = round(max(0.0, kwh * custom_fixed_rate - subsidy), 2)
        return {
            "basic_tariff": 0.0,
            "fuel_charge": 0.0,
            "rebate": 0.0,
            "special_rebate": 0.0,
            "subsidy": round(subsidy, 2),
            "total": net_dollars,
            "effective_rate": round(custom_fixed_rate, 4),
        }

    days = max(1, int(days))
    scale = (days / 60.0) if (days < 55 or days > 65) else 1.0

    calc_rates_raw, raw_limits = reconcile_tariff_tiers(
        custom_rates=tier_rates,
        custom_limits=tier_limits,
    )
    # If rates are provided in HKD/kWh (< 10), convert uniformly to cents for internal calculation
    if calc_rates_raw and max(calc_rates_raw) < 10.0:
        calc_rates = [r * 100.0 for r in calc_rates_raw]
    else:
        calc_rates = list(calc_rates_raw)
    scaled_limits = [lim * scale for lim in raw_limits]

    remaining = kwh
    basic_tariff_cents = 0.0
    for limit, rate in zip(scaled_limits, calc_rates):
        take = min(remaining, limit)
        basic_tariff_cents += take * rate
        remaining -= take
        if remaining <= 0:
            break
    if remaining > 0 and calc_rates:
        basic_tariff_cents += remaining * calc_rates[-1]

    fuel_cents_total = max(0.0, float(kwh)) * fuel_cents
    special_rebate_cents_total = max(0.0, float(kwh)) * special_fuel_rebate_cents

    rebate_cents = 0.0
    rebate_limit = 400 * scale
    if kwh <= rebate_limit:
        if kwh <= 200 * scale:
            rebate_cents = kwh * 17.2
        elif kwh <= 300 * scale:
            rebate_cents = kwh * 16.2
        else:
            rebate_cents = kwh * 15.2

    net_cents = basic_tariff_cents + fuel_cents_total - rebate_cents - special_rebate_cents_total
    gross_dollars = net_cents / 100.0
    net_dollars = round(max(40.0, gross_dollars - subsidy), 2)
    # When consumption is very low (< 30 kWh early in billing cycle), avoid inflating
    # the per-kWh effective rate with the HK$40 minimum bill floor.
    if kwh >= 30.0:
        effective_rate = round(net_dollars / kwh, 4)
    else:
        tier_1_cent = calc_rates[0] if calc_rates else 94.5
        effective_rate = round(max(0.0, gross_dollars) / max(1.0, kwh), 4) if gross_dollars > 0 else round((tier_1_cent + fuel_cents - 17.2) / 100.0, 4)

    return {
        "basic_tariff": round(basic_tariff_cents / 100.0, 2),
        "fuel_charge": round(fuel_cents_total / 100.0, 2),
        "rebate": round(rebate_cents / 100.0, 2),
        "special_rebate": round(special_rebate_cents_total / 100.0, 2),
        "subsidy": round(subsidy, 2),
        "total": net_dollars,
        "effective_rate": effective_rate,
    }


def calculate_tier_consumption(
    kwh: float,
    tier_limits: list[float] | None = None,
    total_tiers: int | None = None,
) -> dict:
    """Calculate the distribution of energy consumption across progressive tariff tiers.

    Returns:
    - current_tier: active tier index (1-based)
    - tier_used: list of kWh used in each tier [used_1, used_2, ...]
    - tier_remaining: list of remaining kWh quota in each bounded tier, None for unbounded
    - breakdown: dict mapping tier_1, tier_2... to used kWh
    """
    rem = max(0.0, float(kwh or 0.0))
    limits = list(tier_limits) if tier_limits is not None else DEFAULT_TIER_LIMITS
    n = total_tiers if (total_tiers and total_tiers > 0) else (len(limits) + 1)

    tier_used = []
    tier_remaining = []
    curr_tier = 1
    accum = 0.0
    for idx, limit in enumerate(limits[: n - 1] if n > 1 else []):
        take = min(rem, limit)
        tier_used.append(round(take, 2))
        rem -= take
        accum += limit
        if float(kwh or 0.0) > accum:
            curr_tier = idx + 2
        tier_remaining.append(round(max(0.0, limit - take), 2))

    if n > len(limits[: n - 1] if n > 1 else []):
        tier_used.append(round(rem, 2))
        tier_remaining.append(None)

    curr_tier = min(curr_tier, n) if n else 1

    return {
        "current_tier": curr_tier,
        "total_tiers": n,
        "tier_used": tier_used,
        "tier_remaining": tier_remaining,
        "breakdown": {f"tier_{i+1}": tier_used[i] for i in range(len(tier_used))},
    }

CONF_CA_NUMBER = "ca_number"
CONF_GET_ACCT = 'get_account'
CONF_GET_BILL = 'get_bill'
CONF_GET_ESTIMATION = 'get_estimation'
CONF_GET_BIMONTHLY = 'get_bimonthly'
CONF_GET_DAILY = 'get_daily'
CONF_GET_HOURLY = 'get_hourly'
CONF_GET_HOURLY_DAYS = 'get_hourly_days'

CONF_RES_ENABLE = 'renewable_energy_sensor_enable'
CONF_RES_NAME = 'renewable_energy_sensor_name'
CONF_RES_TYPE = 'renewable_energy_sensor_type'
CONF_RES_GET_BILL = 'renewable_energy_sensor_get_bill'
CONF_RES_GET_DAILY = 'renewable_energy_sensor_get_daily'
CONF_RES_GET_HOURLY = 'renewable_energy_sensor_get_hourly'
CONF_RES_GET_HOURLY_DAYS = 'renewable_energy_sensor_get_hourly_days'

CONF_COMBINED_TOKENS = 'combined_tokens'

CONF_CUSTOM_FUEL_CENTS = 'custom_fuel_cents'
CONF_CUSTOM_FIXED_RATE = 'custom_fixed_rate'
CONF_CUSTOM_SUBSIDY = 'custom_subsidy'
CONF_CUSTOM_RATE_ENTITY = 'custom_rate_entity'
CONF_CUSTOM_TIER_RATES = 'custom_tier_rates'
CONF_CUSTOM_TIER_LIMITS = 'custom_tier_limits'

TOKEN_COPY_JS = 'copy(JSON.stringify({act: localStorage.getItem("act"), rct: localStorage.getItem("rct")}))'
TOKEN_PRINT_JS = 'JSON.stringify({act: localStorage.getItem("act"), rct: localStorage.getItem("rct")})'

REAUTH_NOTIFICATION_COPY = {
    "en": {
        "title": "CLPHK: Authentication Required",
        "message": (
            "### Authentication Required ({entry_title})\n"
            "CLP credentials have expired or been revoked (automatic refresh retries failed). "
            "Data synchronization is paused, and **all historical data and statistics remain safe**.\n\n"
            "**How to restore in 1 minute:**\n"
            "1. Open an Incognito browser window, log in to `https://www.clp.com.hk`, and press **F12 ➔ Console**.\n"
            f"2. Run `{TOKEN_COPY_JS}` — tokens will be copied to your clipboard automatically (`undefined` return value is normal).\n"
            f"   *(If your clipboard is empty, run `{TOKEN_PRINT_JS}` and copy the displayed line directly — Safari/Chrome `= $2` format is also supported.)*\n"
            "3. **Close the browser window directly** (do NOT click Sign Out).\n"
            "4. Go to **Settings ➔ Devices & Services ➔ CLPHK** and click **Reconfigure / Re-authenticate** to paste."
        ),
    },
    "zh-Hant": {
        "title": "CLPHK：需要重新登入驗證",
        "message": (
            "### 需要重新登入驗證（{entry_title}）\n"
            "中華電力登入憑證已過期或失效（已自動重試刷新但仍失敗）。"
            "資料同步已暫停，**您的歷史用電數據與長效統計記錄完全保留**。\n\n"
            "**一分鐘快速恢復方法：**\n"
            "1. 開啟瀏覽器無痕視窗登入 `https://www.clp.com.hk`，按 **F12 ➔ Console（主控台）**。\n"
            f"2. 執行 `{TOKEN_COPY_JS}` —— 憑證會自動複製到剪貼簿（主控台顯示 `undefined` 屬正常現象）。\n"
            f"   *（若剪貼簿無內容，改執行 `{TOKEN_PRINT_JS}` 並直接複製輸出整行即可，亦支援 Safari/Chrome 末尾帶 `= $2` 的格式。）*\n"
            "3. **直接關閉瀏覽器視窗**（切勿點擊登出）。\n"
            "4. 前往 **設定 ➔ 裝置與服務 ➔ CLPHK**，點擊 **重新設定／重新驗證** 一鍵貼上即可恢復。"
        ),
    },
    "zh-Hans": {
        "title": "CLPHK：需要重新登录验证",
        "message": (
            "### 需要重新登录验证（{entry_title}）\n"
            "中华电力登录凭证已过期或失效（已自动重试刷新但仍失败）。"
            "数据同步已暂停，**您的历史用电数据与长期统计记录均安全保留**。\n\n"
            "**一分钟快速恢复方法：**\n"
            "1. 打开浏览器无痕窗口登录 `https://www.clp.com.hk`，按 **F12 ➔ Console（控制台）**。\n"
            f"2. 运行 `{TOKEN_COPY_JS}` —— 凭证会自动复制到剪贴板（控制台返回 `undefined` 属正常现象）。\n"
            f"   *（若剪贴板为空，可改运行 `{TOKEN_PRINT_JS}` 并直接复制输出整行，也直接兼容 Safari/Chrome 末尾带 `= $2` 的格式。）*\n"
            "3. **直接关闭浏览器窗口**（切勿点击退出登录）。\n"
            "4. 前往 **设置 ➔ 设备与服务 ➔ CLPHK**，点击 **重新配置 / 重新认证** 一键粘贴即可恢复。"
        ),
    },
}


def resolve_language(language: str | None) -> str:
    """Resolve Home Assistant language tag to 'en', 'zh-Hant', or 'zh-Hans' (English fallback)."""
    if not language or not isinstance(language, str):
        return "en"
    norm = language.strip().lower().replace("_", "-")
    if norm in ("zh-hans", "zh-cn", "zh-sg", "zh-my") or norm.startswith("zh-hans-"):
        return "zh-Hans"
    if norm in ("zh-hant", "zh-hk", "zh-tw", "zh-mo") or norm.startswith("zh-hant-") or norm == "zh":
        return "zh-Hant"
    return "en"


def get_reauth_notification(language: str | None, entry_title: str = "CLP") -> tuple[str, str]:
    """Return localized (title, message) for re-authentication notification with English fallback."""
    lang = resolve_language(language)
    copy = REAUTH_NOTIFICATION_COPY.get(lang, REAUTH_NOTIFICATION_COPY["en"])
    return copy["title"], copy["message"].replace("{entry_title}", entry_title or "CLP")

