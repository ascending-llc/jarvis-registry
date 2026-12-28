# /// script
# requires-python = ">=3.12"
# dependencies = ["playwright==1.56.0"]
# ///
"""AS-2116 browser and HTTP acceptance. Requires uv and Google Chrome.

./scripts/verify_as2116_demo.sh                   Isolated local stack, automatic test identity
./scripts/verify_as2116_demo.sh --quick-start     Standard Quick Start ports, interactive SSO
./scripts/verify_as2116_demo.sh --demo --public   DEMO preflight without signing in
./scripts/verify_as2116_demo.sh --demo            DEMO with interactive SSO in a fresh window

Only the isolated local run creates a public test client or exercises invalid secrets.
No existing browser profile, client secret or copied user cookies are required.
"""

import argparse
import base64
import hashlib
import html
import json
import secrets
import sys
from dataclasses import dataclass
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import APIRequestContext, APIResponse, Error, Page, Response, sync_playwright


@dataclass(frozen=True)
class Target:
    ui: str
    registry: str
    auth: str
    idp: str | None = None

    @property
    def callback(self) -> str:
        return self.registry + "/redirect"


LOCAL = Target(
    "http://127.0.0.1:21161/gateway",
    "http://127.0.0.1:21161/gateway",
    "http://127.0.0.1:21163",
    "http://127.0.0.1:21164",
)
QUICK_START = Target("http://localhost", "http://localhost:7860", "http://localhost:8888")
DEMO = Target(
    "https://jarvis-demo.ascendingdc.com/gateway",
    "https://jarvis-demo.ascendingdc.com/gateway",
    "https://jarvis-demo.ascendingdc.com/auth",
)
DESKTOP = "jarvis-registry-claude-desktop"
DESKTOP_CALLBACK = "http://127.0.0.1:47280/callback"
TEST_CALLBACK = "https://as2116.example/callback"
CONSENT = "/oauth2/redirect-error-consent"
TIMEOUT = 180_000


def require(ok: object, message: str) -> None:
    if not ok:
        raise AssertionError(message)


def expect(response: APIResponse | Response, *statuses: int) -> None:
    path = urlsplit(response.url).path
    require(response.status in statuses, f"{path} 返回 HTTP {response.status}，预期 {statuses}")


def query(url: str, expected: str) -> dict[str, list[str]]:
    parts = urlsplit(url)
    require(parts._replace(query="").geturl() == expected, f"跳转目标与预期不符，预期路径 {urlsplit(expected).path}")
    return parse_qs(parts.query, keep_blank_values=True)


def redirect(response: APIResponse | Response, expected: str) -> dict[str, list[str]]:
    expect(response, 302, 303)
    return query(response.headers.get("location", ""), expected)


def get(api: APIRequestContext, url: str, status: int = 200) -> APIResponse:
    response = api.get(url, max_redirects=0)
    expect(response, status)
    return response


def check_error(params: dict[str, list[str]], state: str) -> None:
    require(
        params
        == {
            "error": ["invalid_scope"],
            "error_description": ["Requested scopes are not available for this user"],
            "state": [state],
        },
        "应只返回 invalid_scope、说明和原始 state",
    )


def confirm(
    api: APIRequestContext,
    site: Target,
    pending: APIResponse | Response,
    uri: str,
    state: str,
    decision: str,
    error: str = "invalid_scope",
) -> None:
    endpoint = site.auth + CONSENT
    params = redirect(pending, endpoint)
    require(
        set(params) == {"nonce"} and len(params["nonce"]) == 1 and params["nonce"][0], "确认链接应仅包含一次性 nonce"
    )
    nonce = params["nonce"][0]
    content = get(api, pending.headers["location"]).text()
    require(
        f"<code>{html.escape(uri)}</code>" in content and f"<code>{error}</code>" in content,
        "确认页缺少目标地址或预期错误",
    )
    for action in ("approve", "deny"):
        require(f'action="{urlsplit(endpoint).path}/{action}"' in content, "确认页操作地址有误")
    require(f'name="nonce" value="{nonce}"' in content, "表单 nonce 不一致")
    # Never follow the client redirect, even when the user explicitly approves it.
    result = api.post(f"{endpoint}/{decision}", form={"nonce": nonce}, max_redirects=0)
    if decision == "approve":
        check_error(redirect(result, uri), state)
    else:
        denied = redirect(result, site.ui + "/login")
        require(denied.get("error") == ["access_denied"] and "code" not in denied, "取消后未安全返回登录页")
    get(api, pending.headers["location"], 400)
    if site.idp and error == "invalid_scope":
        # Repeat with the original local nonce. A missing browser cookie alone also returns 400.
        repeated = api.post(
            f"{endpoint}/{decision}",
            form={"nonce": nonce},
            headers={"Cookie": f"oauth2_consent_nonce={nonce}"},
            max_redirects=0,
        )
        expect(repeated, 400)
        require(repeated.json()["detail"].startswith("This link has expired"), "确认记录未被一次性消费")


def preflight(api: APIRequestContext, site: Target, provider: str) -> tuple[str, str]:
    get(api, site.ui + "/api/auth/me", 401)
    config = get(api, site.ui + "/api/auth/config").json()
    require(config["auth_server_url"].rstrip("/") == site.auth, "前端与预期的 Auth Server 地址不一致")
    providers = get(api, site.auth + "/oauth2/providers").json()["providers"]
    names = {item["name"]: item["display_name"] for item in providers}
    require(provider in names, f"未启用 {provider}，请通过 --provider 选择已启用的登录方式")
    ui_providers = get(api, site.ui + "/api/auth/providers").json()["providers"]
    require(
        any(item["name"] == provider and item["display_name"] == names[provider] for item in ui_providers),
        "Dashboard 登录列表与 Auth Server 不一致，请检查内部服务地址和路径前缀",
    )
    if site.idp:
        require(names[provider] == "AS-2116 Local", "自动登录只允许使用本地测试身份服务")
    start = get(api, site.ui + "/redirect/" + provider, 302)
    login = site.auth + "/oauth2/login/" + provider
    params = redirect(start, login)
    require(
        params["redirect_uri"] == [site.callback] and params["response_type"] == ["code"],
        "Registry 回调地址或授权类型不匹配",
    )
    require(params["code_challenge_method"] == ["S256"] and params["code_challenge"][0], "缺少 S256 PKCE")
    print("[PASS] 匿名会话、Provider、Registry 与 Auth Server 回调地址、S256 PKCE")

    for name in ("google", "entra"):
        removed = get(api, f"{site.auth}/oauth2/logout/{name}?{urlencode({'redirect_uri': TEST_CALLBACK})}", 404)
        require("location" not in removed.headers, "已移除的退出接口仍有重定向")
    print("[PASS] 两个旧 Provider 退出接口均返回 404 且无 Location")

    callback = site.callback
    parts = urlsplit(callback)
    other_port = parts._replace(netloc=f"{parts.hostname}:21169").geturl()
    original = {key: value[0] for key, value in params.items()}
    for uri in (TEST_CALLBACK, callback + "-other", callback + "?extra=1", callback + "/", other_port):
        attempt = api.get(login, params={**original, "redirect_uri": uri}, max_redirects=0)
        cookies = {c["name"].removeprefix("__Host-") for c in api.storage_state()["cookies"]}
        require("oauth2_temp_session" not in cookies, "错误回调仍建立临时登录会话")
        if uri.startswith(("http://127.0.0.1:", "http://localhost:")):
            confirm(api, site, attempt, uri, params["state"][0], "deny", "invalid_request")
        else:
            expect(attempt, 400)
            require(
                attempt.json().get("error") == "invalid_request" and "location" not in attempt.headers,
                "错误回调未被拒绝",
            )
    print("[PASS] 非注册域名、路径、查询参数、尾斜杠和端口均不能进入身份认证")
    # Stop before the IdP. A mismatched Registry URL must fail even in public-only mode.
    accepted = get(api, start.headers["location"], 302)
    location = accepted.headers["location"]
    if site.idp:
        redirect(accepted, site.idp + "/authorize")
    else:
        host = "login.microsoftonline.com" if provider == "entra" else "accounts.google.com"
        require(urlsplit(location).scheme == "https" and urlsplit(location).netloc == host, "非预期的身份提供商")
    sent = parse_qs(urlsplit(location).query)
    require(sent.get("redirect_uri") == [site.auth + "/oauth2/callback/" + provider], "IdP 回调地址错误")
    require(sent.get("state") and sent["state"] != params["state"], "缺少独立的登录 state")
    print("[PASS] 注册的回调可以进入预期的身份提供商，匿名检查止于跳转前")
    return params["client_id"][0], names[provider]


def dashboard(page: Page, site: Target, provider: str, display: str) -> None:
    api = page.context.request
    start = site.ui + "/redirect/" + provider
    login = site.auth + "/oauth2/login/" + provider
    callback = site.auth + "/oauth2/callback/" + provider
    hops: dict[str, Response] = {}

    def capture(response: Response) -> None:
        path = response.url.partition("?")[0]
        if path in (start, login, callback, site.callback):
            hops[path] = response

    page.on("response", capture)
    page.goto(site.ui + "/login")
    if not site.idp:
        print("[INFO] 请在独立 Chrome 窗口完成 SSO / MFA，脚本不会读取已有浏览器会话。", flush=True)
    page.get_by_role("button", name="Continue with " + display, exact=True).click()
    page.locator('button[aria-haspopup="menu"][title]').first.wait_for(timeout=TIMEOUT)
    page.remove_listener("response", capture)
    require(len(hops) == 4, "未观察到完整的 Dashboard OAuth 跳转")
    params = redirect(hops[start], login)
    expect(hops[login], 302)
    returned = redirect(hops[callback], site.callback)
    require(returned["code"][0] and returned["state"] == params["state"], "Dashboard 授权码或 state 错误")
    expect(hops[site.callback], 302)
    me = get(api, site.ui + "/api/auth/me").json()
    require(me.get("userId") and me.get("scopes"), "新登录会话缺少用户或权限")
    print("[PASS] Dashboard 登录、实际授权码兑换、状态校验、会话和用户权限")
    page.locator('button[aria-haspopup="menu"][title]').first.click()
    with page.expect_response(site.ui + "/redirect/logout") as logout:
        page.get_by_text("Sign out", exact=True).click()
    expect(logout.value, 204)
    page.wait_for_url(site.ui + "/login")
    get(api, site.ui + "/api/auth/me", 401)
    print("[PASS] Dashboard 正常退出，会话从 200 恢复到 401")


def authorize(
    page: Page, site: Target, provider: str, client: str, uri: str, *, scope: str = "as2116-unavailable"
) -> tuple[APIResponse | Response, str, str]:
    verifier = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(24)
    params = {
        "client_id": client,
        "redirect_uri": uri,
        "response_type": "code",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
    }
    if scope:
        params["scope"] = scope
    login = site.auth + "/oauth2/login/" + provider + "?" + urlencode(params)
    callback = site.auth + "/oauth2/callback/" + provider
    # Use non-following HTTP requests for local code exchange and the reserved DCR domain.
    # The static client exercises the same browser flow in all environments.
    if site.idp and client != DESKTOP:
        api = page.context.request
        first = get(api, login, 302)
        sent = redirect(first, site.idp + "/authorize")
        require(sent["redirect_uri"] == [callback], "本地 IdP 回调地址不符")
        identity = get(api, first.headers["location"], 303)
        require(redirect(identity, callback)["state"] == sent["state"], "本地 IdP state 不匹配")
        return get(api, identity.headers["location"], 302), state, verifier

    if not site.idp:
        print("[INFO] 验证第三方授权确认页，如有提示请在浏览器中完成 SSO。", flush=True)
    with page.expect_response(lambda r: r.url.partition("?")[0] == callback, timeout=TIMEOUT) as result:
        page.goto(login, wait_until="commit")
    redirect(result.value, site.auth + CONSENT)
    page.wait_for_url(site.auth + CONSENT + "?**", timeout=TIMEOUT)
    for label in ("Send error to application", "Cancel"):
        page.get_by_role("button", name=label, exact=True).wait_for()
    return result.value, state, verifier


def local_checks(page: Page, client: str) -> None:
    api = page.context.request
    response, state, verifier = authorize(page, LOCAL, "entra", client, LOCAL.callback, scope="")
    params = redirect(response, LOCAL.callback)
    require(params["state"] == [state] and params["code"][0], "未获得真实 Registry 授权码")
    grant = {
        "client_id": client,
        "redirect_uri": LOCAL.callback,
        "code": params["code"][0],
        "grant_type": "authorization_code",
        "code_verifier": verifier,
    }
    for secret in (None, "", "sëcret", "\ud800"):
        body = grant if secret is None else {**grant, "client_secret": secret}
        result = api.post(
            LOCAL.auth + "/oauth2/token",
            data=json.dumps(body, ensure_ascii=True),
            headers={"Content-Type": "application/json"},
            max_redirects=0,
        )
        expect(result, 400)
        payload = result.json()
        require(
            payload.get("error") == "invalid_client" and "access_token" not in payload, "无效密钥应返回 invalid_client"
        )
    print("[PASS] 本地有效授权码搭配缺失、空、非 ASCII 和异常 Unicode 密钥均返回 400 invalid_client")

    response, state, _ = authorize(page, LOCAL, "entra", client, LOCAL.callback)
    check_error(redirect(response, LOCAL.callback), state)
    print("[PASS] Registry 权限不足时直接返回 invalid_scope，不经过第三方确认页")

    registered = api.post(
        LOCAL.auth + "/oauth2/register",
        data={"client_name": "AS-2116 local", "redirect_uris": [TEST_CALLBACK], "token_endpoint_auth_method": "none"},
        max_redirects=0,
    )
    expect(registered, 200, 201)
    dcr = registered.json()["client_id"]
    for decision in ("approve", "deny"):
        pending, state, _ = authorize(page, LOCAL, "entra", dcr, TEST_CALLBACK)
        confirm(api, LOCAL, pending, TEST_CALLBACK, state, decision)
    print("[PASS] 动态注册的第三方客户端须先确认，批准只返回错误与 state，取消返回登录页")


def run() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--local", action="store_true", help="使用 AS-2116 本地隔离部署（默认）")
    target.add_argument("--quick-start", action="store_true", help="使用 Quick Start 默认端口和真实 SSO")
    target.add_argument("--demo", action="store_true", help="连接 DEMO，使用真实 SSO")
    parser.add_argument("--public", action="store_true", help="只执行匿名预检")
    parser.add_argument("--provider", choices=["entra", "google"], default="entra")
    parser.add_argument("--show", action="store_true", help="显示本地 Chrome 窗口")
    args = parser.parse_args()
    site = DEMO if args.demo else QUICK_START if args.quick_start else LOCAL
    print(f"[INFO] AS-2116 {site.ui} / {args.provider}", flush=True)
    with sync_playwright() as runner:
        api = runner.request.new_context()
        try:
            client, display = preflight(api, site, args.provider)
        finally:
            api.dispose()
        if args.public:
            print("[PASS] 匿名预检完成，未执行登录验收")
            return
        with runner.chromium.launch(channel="chrome", headless=bool(site.idp and not args.show)) as browser:
            with browser.new_context() as context:
                page = context.new_page()
                dashboard(page, site, args.provider, display)
                if site.idp:
                    local_checks(page, client)
                else:
                    print("[SKIP] 本地专用的异常密钥、Registry 权限不足及动态客户端注册用例")
                for decision in ("approve", "deny"):
                    pending, state, _ = authorize(page, site, args.provider, DESKTOP, DESKTOP_CALLBACK)
                    confirm(context.request, site, pending, DESKTOP_CALLBACK, state, decision)
                print("[PASS] 桌面客户端权限不足时必须先确认，批准和取消正常，已用链接失效")
    print("[PASS] AS-2116 端到端验收完成")


if __name__ == "__main__":
    try:
        run()
    except KeyboardInterrupt:
        sys.exit(130)
    except AssertionError as exc:
        sys.exit(f"[FAIL] {exc}")
    except (Error, KeyError, ValueError, TypeError, IndexError, AttributeError) as exc:
        # Browser errors may contain full callback URLs, codes or cookies.
        sys.exit(f"[FAIL] {type(exc).__name__}，请确认部署、Chrome、登录提供商和上一步检查结果。")
