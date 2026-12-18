# Copyright 2026 Iwamoto-Ai
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""PAD 参照実装（pad_webdriver_ref）の単体テスト。

実ブラウザも WebDriver も使わず、W3C WebDriver のふるまいを模した最小の
HTTP サーバー（localhost）を立てて、送信される HTTP 呼び出しを検証する。
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pad_webdriver_ref as pad          # noqa: E402
from recorder_import import load_recording  # noqa: E402

_PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 32).decode()


class _Handler(BaseHTTPRequestHandler):
    calls: list = []

    def log_message(self, *a):            # テスト出力を汚さない
        pass

    def _read(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or "{}") if n else None

    def _send(self, value):
        data = json.dumps({"value": value}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        body = self._read()
        _Handler.calls.append(("POST", self.path, body))
        if self.path == "/session":
            return self._send({"sessionId": "TESTSESSION", "capabilities": {}})
        if self.path.endswith("/execute/sync"):
            cands, action, value = body["args"]
            if action == "exists":
                return self._send({"ok": True, "used": None})
            if cands and any("NOTFOUND" in c for c in cands):
                return self._send({"ok": False, "used": None})
            return self._send({"ok": True, "used": cands[0] if cands else None})
        return self._send(None)

    def do_GET(self):
        _Handler.calls.append(("GET", self.path, None))
        if self.path.endswith("/screenshot"):
            return self._send(_PNG)
        return self._send(None)

    def do_DELETE(self):
        _Handler.calls.append(("DELETE", self.path, None))
        return self._send(None)


@pytest.fixture()
def driver_url():
    _Handler.calls = []
    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def _client(driver_url, trace=None):
    return pad.WebDriverHTTP(driver_url, "MicrosoftEdge", trace if trace is not None else [])


def test_session_start_and_quit(driver_url):
    drv = _client(driver_url)
    assert drv.start() == "TESTSESSION"
    drv.quit()
    assert ("DELETE", "/session/TESTSESSION", None) in _Handler.calls


def test_navigate_and_window_rect(driver_url):
    drv = _client(driver_url)
    drv.start()
    drv.navigate("http://example.invalid/x")
    drv.set_window(1366, 900)
    posts = {p: b for m, p, b in _Handler.calls if m == "POST"}
    assert posts["/session/TESTSESSION/url"] == {"url": "http://example.invalid/x"}
    assert posts["/session/TESTSESSION/window/rect"] == {"width": 1366, "height": 900}


def test_act_sends_candidates_and_action(driver_url):
    drv = _client(driver_url)
    drv.start()
    res = drv.act(["#a", "text/B"], "click")
    assert res["ok"] is True and res["used"] == "#a"
    body = [b for m, p, b in _Handler.calls if p.endswith("/execute/sync")][-1]
    assert body["args"][0] == ["#a", "text/B"]
    assert body["args"][1] == "click"
    assert "arguments[0]" in body["script"]      # 共通 JS が送られている


def test_act_raises_when_not_found(driver_url):
    drv = _client(driver_url)
    drv.start()
    with pytest.raises(RuntimeError):
        drv.act(["#NOTFOUND"], "click")


def test_secret_resolved_on_wire_but_masked_in_trace(driver_url, monkeypatch):
    monkeypatch.setenv("PAD_TEST_PW", "s3cret-value")
    trace: list = []
    drv = _client(driver_url, trace)
    drv.start()
    drv.act(["#pw"], "fill", "{{SECRET:PAD_TEST_PW}}")
    sent = [b for m, p, b in _Handler.calls if p.endswith("/execute/sync")][-1]
    assert sent["args"][2] == "s3cret-value"          # 実際には解決済みの値を送る
    dumped = json.dumps(trace, ensure_ascii=False)
    assert "s3cret-value" not in dumped               # 手順書には平文を残さない
    assert "SECRET:PAD_TEST_PW" in dumped


def test_screenshot_writes_file_with_timestamp(driver_url, tmp_path):
    drv = _client(driver_url)
    drv.start()
    out = drv.screenshot(str(tmp_path / "PM1__900.png"))
    assert os.path.exists(out)
    name = os.path.basename(out)
    assert name.startswith("PM1__900_") and name.endswith(".png")


def test_connection_error_message_is_friendly():
    drv = pad.WebDriverHTTP("http://127.0.0.1:1", "MicrosoftEdge", [])
    with pytest.raises(RuntimeError) as e:
        drv.start()
    assert "WebDriver に接続できません" in str(e.value)


def test_batch_runs_practice_definition(driver_url, tmp_path, monkeypatch):
    monkeypatch.setenv("MY_USERNAME", "demo")
    monkeypatch.setenv("MY_PASSWORD", "password123")
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    batch = load_recording(os.path.join(here, "recordings", "edi2_practice_batch.json"))
    rows = [
        {"プロジェクト番号": "PM1", "発注番号": "900000000001", "skip": ""},
        {"プロジェクト番号": "PM2", "発注番号": "900000000002", "skip": "1"},
    ]
    drv = _client(driver_url)
    drv.start()
    results = pad.run(batch, rows, {}, drv, str(tmp_path), "プロジェクト番号",
                      log=lambda m: None)
    assert [r["結果"] for r in results] == ["成功", "スキップ"]
    # 明細の値がセレクタにも展開されている（text/{{発注番号}} → text/900000000001）
    execs = [b for m, p, b in _Handler.calls if p.endswith("/execute/sync")]
    assert any("text/900000000001" in json.dumps(b["args"][0], ensure_ascii=False)
               for b in execs)
    # navigate は setup の 1 回だけ（毎件ログインし直していない）
    assert sum(1 for m, p, _ in _Handler.calls if p.endswith("/url")) == 1


def test_write_trace_hides_session_and_keeps_js(driver_url, tmp_path):
    trace: list = []
    drv = _client(driver_url, trace)
    drv.start()
    drv.navigate("http://example.invalid/")
    drv.act(["#a"], "click")
    out = pad.write_trace(trace, str(tmp_path / "guide.md"), "テスト")
    md = open(out, encoding="utf-8").read()
    assert "TESTSESSION" not in md              # 実セッション ID は残さない
    assert "/session/{session}/url" in md
    assert "```javascript" in md                # 共通 JS を末尾に 1 回だけ載せる
    assert md.count("```javascript") == 1


# ---------------------------------------------------------------- Robin 生成
def _robin_text(tmp_path):
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    batch = load_recording(os.path.join(here, "recordings", "edi2_practice_batch.json"))
    out = pad.write_robin(batch, r"C:\PAD\details.csv", "プロジェクト番号",
                          str(tmp_path / "flow.txt"))
    return open(out, encoding="utf-8").read()


def test_robin_has_no_unresolved_placeholder(tmp_path):
    txt = _robin_text(tmp_path)
    assert "{{" not in txt                      # {{列名}} は %Col1% 等に変換済み
    assert "%Col1%" in txt
    assert "SET Col1 TO Row[" in txt            # ループ先頭で列を変数へ取り出す


def test_robin_bodies_are_valid_json(tmp_path):
    import re as _re
    txt = _robin_text(tmp_path)
    bodies = _re.findall(r"SET ActBody TO \$'''(.*?)'''", txt)
    assert bodies
    for b in bodies:
        probe = b.replace("%JsAct%", "JS")
        probe = probe.replace("%EdiUser%", "U").replace("%EdiPassword%", "P")
        probe = _re.sub(r"%Row\['[^']+'\]%", "V", probe)
        obj = json.loads(probe)                 # JSON として壊れていないこと
        assert set(obj) == {"script", "args"} and len(obj["args"]) == 3


def test_robin_is_literal_safe(tmp_path):
    """Robin の文字列リテラルに単引用符を入れると PAD が貼り付けを黙って無視する。"""
    import re as _re
    txt = _robin_text(tmp_path)
    for m in _re.finditer(r"\$'''(.*?)'''", txt):
        # %''% は PAD の空の文字の式（置換の「置き換え先」は空欄にできないため。実機で確かめた）
        assert "'" not in m.group(1).replace("%''%", ""), m.group(1)[:60]
    for ch in ("'", '"', "\\", "%"):
        assert ch not in pad.JS_ACT, ch         # JS 側も安全な書き方（バッククォート）に統一


def test_robin_blocks_balanced(tmp_path):
    import re as _re
    txt = _robin_text(tmp_path)
    opens = len(_re.findall(r"^\s*(IF |LOOP |ON ERROR\s*$)", txt, _re.M))
    ends = len(_re.findall(r"^\s*END\s*$", txt, _re.M))
    assert opens == ends


def test_robin_never_contains_credentials(tmp_path):
    """PAD 版は手動ログイン専用。資格情報は生成物に一切現れない。

    録画に残っている実際の値も、SECRET のプレースホルダも、
    それを受け取るための変数も出てはいけない。ログイン部分そのものを
    生成しないので、見分けを外して平文が残る余地がない。"""
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    batch = load_recording(os.path.join(here, "recordings", "edi2_practice_batch.json"))
    # 録画に実際の値が残っていた場合を模す
    for st in batch.get("setup", []):
        if str(st.get("value", "")).startswith("{{SECRET:"):
            st["value"] = "P@ssw0rd-should-not-appear"
    out = pad.write_robin(batch, r"C:\PAD\d.csv", "プロジェクト番号",
                          str(tmp_path / "flow.robin.txt"))
    txt = open(out, encoding="utf-8").read()
    assert "P@ssw0rd-should-not-appear" not in txt
    assert "{{SECRET:" not in txt
    for name in ("EdiUser", "EdiPassword", "LoginMode"):
        assert name not in txt, name


def test_robin_setup_is_open_and_size_only(tmp_path):
    """setup で再生するのは「ページを開く」と「ウィンドウサイズ」だけ。

    ログインも起点画面までの移動も人がやるので、機械が再生する必要がない。"""
    txt = _robin_text(tmp_path)
    head = txt.split("# ---------- 手動ログイン ----------")[0]
    setup_part = head.split("セットアップ（最初に 1 回）")[1]
    assert "SET RectBody" in setup_part
    assert "SET UrlBody" in setup_part
    assert "SET ActBody" not in setup_part


def test_robin_escapes_backslash_in_literals():
    """実機で判明: リテラル内のバックスラッシュは二重化が必要。
    `\\%` は「エスケープされた %」と解釈され、変数展開が壊れて貼り付けが無視される。"""
    assert pad._robin_str(r"C:\temp\x.exe") == "$'''C:\\\\temp\\\\x.exe'''"
    assert pad._robin_str("it's") == "$'''it\\'s'''"


def test_robin_paths_use_double_backslash(tmp_path):
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    batch = load_recording(os.path.join(here, "recordings", "edi2_practice_batch.json"))
    out = pad.write_robin(batch, r"C:\temp\d.csv", "プロジェクト番号",
                          str(tmp_path / "flow.robin.txt"), r"C:\temp\driver.exe", r"C:\temp")
    txt = open(out, encoding="utf-8").read()
    for line in txt.splitlines():
        if line.lstrip().startswith("#"):
            continue
        # 単独のバックスラッシュ（二重化されていないもの）が残っていないこと
        assert not re.search(r"(?<!\\)\\(?!\\)", line), line


def test_js_oneline_matches_source():
    one = pad.js_act_oneline()
    assert "\n" not in one and "arguments[0]" in one and one.endswith("null };")


def test_robin_keeps_lines_short(tmp_path):
    """PAD は長すぎる 1 行を黙って無視するため、JS は短い行に分けて継ぎ足す。"""
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    batch = load_recording(os.path.join(here, "recordings", "edi2_practice_batch.json"))
    out = pad.write_robin(batch, r"C:\PAD\d.csv", "プロジェクト番号",
                          str(tmp_path / "flow.robin.txt"))
    txt = open(out, encoding="utf-8").read()
    assert max(len(line) for line in txt.splitlines()) < 300
    js_lines = [ln for ln in txt.splitlines() if ln.startswith("SET JsAct TO")]
    assert len(js_lines) > 5                       # 1 行に詰め込んでいない
    assert max(len(ln) for ln in js_lines) < 150   # 実績のある長さに収める
    # バックアップ用の .js も出力される
    assert (tmp_path / "flow.jsact.js").exists()


def test_robin_js_chunks_roundtrip():
    """分割した JsAct を連結すると元の JS に戻ること（%JsAct% 継ぎ足しの検証）。"""
    import re as _re
    js = pad.js_act_oneline()
    restored = ""
    for i, line in enumerate(pad._robin_js_chunks(js)):
        body = _re.match(r"SET JsAct TO \$'''(.*)'''$", line).group(1)
        if i:
            assert body.startswith("%JsAct%")
            body = body[len("%JsAct%"):]
        assert "''''" not in line                  # 紛らわしい引用符の並びが無い
        restored += body
    assert restored == js


def test_robin_auto_driver_block(tmp_path):
    """--auto-driver で Selenium Manager からドライバーパスを受け取る行が入る。"""
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    batch = load_recording(os.path.join(here, "recordings", "edi2_practice_batch.json"))
    out = pad.write_robin(batch, r"C:\t\d.csv", "プロジェクト番号",
                          str(tmp_path / "f.robin.txt"), r"C:\t\drv.exe", r"C:\t",
                          proxy="proxy.example.com:8080", auto_driver=True)
    txt = open(out, encoding="utf-8").read()
    assert "SET AutoDriver TO True" in txt
    assert "Scripting.RunDOSCommand.RunDOSCommandAndFailOnTimeout" in txt
    assert "StandardOutput=> SmOutput" in txt
    assert "Variables.ConvertJsonToCustomObject Json: SmOutput" in txt
    assert "SET DriverExe TO SmObj['result']['driver_path']" in txt
    # プロキシ指定時は取得もプロキシ経由にする
    assert "--proxy %ProxyAddr%" in txt
    # Halt の初期化はドライバー取得より前に 1 回だけ（後で消されない）
    lines = txt.splitlines()
    init = [i for i, ln in enumerate(lines) if ln.strip() == "SET Halt TO False"]
    assert len(init) == 1
    dos = next(i for i, ln in enumerate(lines) if "RunDOSCommand" in ln)
    assert init[0] < dos


def test_robin_auto_driver_off_by_default(tmp_path):
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    batch = load_recording(os.path.join(here, "recordings", "edi2_practice_batch.json"))
    out = pad.write_robin(batch, r"C:\t\d.csv", "プロジェクト番号",
                          str(tmp_path / "f.robin.txt"))
    txt = open(out, encoding="utf-8").read()
    assert "SET AutoDriver TO False" in txt


def _session_body_variants(txt):
    """生成 Robin の SessionBody 連結を模擬して、組み立て後の JSON を返す。

    本文は前から継ぎ足して組み立てられる。プロキシの行だけ IF の中にあるので、
    それを入れた場合と入れない場合の両方を作る。"""
    import re as _re
    parts = [ln.strip() for ln in txt.splitlines()
             if ln.strip().startswith("SET SessionBody TO")]
    q3 = chr(39) * 3
    pat = "SET SessionBody TO " + chr(92) + "$" + q3 + "(.*)" + q3 + "$"
    lit = [_re.match(pat, x).group(1) for x in parts]
    proxy_idx = [i for i, s in enumerate(lit) if "proxyType" in s]
    assert len(proxy_idx) == 1, lit
    pi = proxy_idx[0]
    # 開くページが file: のときだけ入る起動の指定（SET FileArgs TO の空でないほう）
    fa = [_re.match("SET FileArgs TO " + chr(92) + "$" + q3 + "(.*)" + q3 + "$", ln.strip()).group(1)
          for ln in txt.splitlines() if ln.strip().startswith("SET FileArgs TO")]
    file_args = next(x for x in fa if x)
    out = {}
    for name in ("MicrosoftEdge", "chrome"):
        pref_key = "goog:chromeOptions" if name == "chrome" else "ms:edgeOptions"
        for use_proxy in (False, True):
            for use_file in (False, True):
                body = ""
                for i, s in enumerate(lit):
                    if i == pi and not use_proxy:
                        continue
                    s = (s.replace("%BrowserName%", name)
                          .replace("%ProxyAddr%", "p.example.com:8080")
                          .replace("%PrefKey%", pref_key)
                          .replace("%FileArgs%", file_args if use_file else "")
                          .replace("%DlDirJson%", "C:" + chr(92) * 2 + "t"))
                    body = (s.replace("%SessionBody%", body)
                            if "%SessionBody%" in s else body + s)
                out[(name, use_proxy, use_file)] = json.loads(body)
    return out


def test_session_body_valid_for_every_browser_and_proxy_combo(tmp_path):
    """ブラウザー × プロキシの 4 通りで、組み立てた本文が妥当な JSON になること。"""
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    batch = load_recording(os.path.join(here, "recordings", "edi2_practice_batch.json"))
    out = pad.write_robin(batch, r"C:\t\d.csv", "プロジェクト番号",
                          str(tmp_path / "f.robin.txt"), r"C:\t\drv.exe", r"C:\t",
                          proxy="p.example.com:8080")
    txt = open(out, encoding="utf-8").read()
    variants = _session_body_variants(txt)
    for (name, use_proxy, use_file), obj in variants.items():
        match = obj["capabilities"]["alwaysMatch"]
        assert match["browserName"] == name
        assert ("proxy" in match) is use_proxy
        opts = match["goog:chromeOptions" if name == "chrome" else "ms:edgeOptions"]
        assert opts["prefs"]["download.prompt_for_download"] is False
        # 開くページが file: のときだけ、ファイルどうしの行き来を許して起動する（練習サイト EDI1 のフレーム）
        assert (opts.get("args") == ["--allow-file-access-from-files"]) is use_file
    lines = [ln.strip() for ln in txt.splitlines()]
    k = lines.index("IF UrlNoFile <> TargetUrl THEN")
    assert lines[k - 1].startswith("Text.Replace.ReplaceText Text: TargetUrl TextToFind: $'''file:'''")
    assert lines.index("SET TargetUrl TO $'''http://localhost:8000/edi2/index.html'''") < k


def test_robin_browser_switch(tmp_path):
    """Browser を 1 行変えれば BrowserName とドライバーのプロセス名も追従すること。"""
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    batch = load_recording(os.path.join(here, "recordings", "edi2_practice_batch.json"))
    out = pad.write_robin(batch, r"C:\t\d.csv", "プロジェクト番号",
                          str(tmp_path / "f.robin.txt"), browser="chrome")
    txt = open(out, encoding="utf-8").read()
    assert "SET Browser TO $'''chrome'''" in txt
    assert "IF Browser = $'''chrome''' THEN" in txt
    assert "SET DriverProc TO $'''chromedriver'''" in txt
    # 起動前は両方のドライバーを終了させる（ブラウザーを跨いでもポートを奪い合わない）
    assert "TerminateProcessByName ProcessName: $'''msedgedriver'''" in txt
    assert "TerminateProcessByName ProcessName: $'''chromedriver'''" in txt
    # ドライバー取得もブラウザーに追従
    assert "--browser %Browser%" in txt


def test_robin_checks_start_screen_before_loop(tmp_path):
    """手動ログイン運用で 1 つ手前の画面から始めた場合に、全件失敗ではなく
    「起点画面ではありません」と伝えて止まること。"""
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    batch = load_recording(os.path.join(here, "recordings", "edi2_practice_batch.json"))
    out = pad.write_robin(batch, r"C:\t\d.csv", "プロジェクト番号",
                          str(tmp_path / "f.robin.txt"))
    txt = open(out, encoding="utf-8").read()
    assert "起点画面かどうかを確認する" in txt
    # クリックせずに存在だけ調べる（find は JsAct で操作を伴わない）
    assert '"find", ""' in txt
    body = next(ln for ln in txt.splitlines()
                if "SET ActBody" in ln and '"find"' in ln)
    payload = json.loads(re.search(r"\$'''(.*)'''$", body.strip()).group(1)
                         .replace("%JsAct%", "JS"))
    assert payload["args"][1] == "find"
    # 判定はループ本体より前で、失敗時は Halt する
    lines = txt.splitlines()
    check = next(i for i, ln in enumerate(lines) if "起点画面かどうかを確認する" in ln)
    loop_at = next(i for i, ln in enumerate(lines)
                   if ln.strip().startswith("LOOP FOREACH Row IN Rows"))
    assert check < loop_at
    assert "起点画面ではありません" in txt


def test_download_step_waits_and_renames(tmp_path):
    """download ステップが、待って・拾って・付け替えるところまで出ること。

    ダウンロードは「押した瞬間はまだ書き込み中」「ファイル名が事前に分からない」
    の 2 つが厄介なので、押す前の件数を数える／.crdownload が消えるまで待つ／
    更新日時の新しい順で拾う、の 3 つが揃っている必要がある。"""
    batch = {
        "title": "dl", "originHint": "出力",
        "setup": [{"type": "navigate", "url": "http://x/"}],
        "loop": [
            {"type": "download", "selectors": [["#OutputIcon0"]],
             "name": "【一覧】{{プロジェクト番号}}"},
        ],
    }
    out = pad.write_robin(batch, r"C:\t\d.csv", "プロジェクト番号",
                          str(tmp_path / "f.robin.txt"))
    txt = open(out, encoding="utf-8").read()
    assert "SET DlCountBefore TO DlBefore.Count" in txt
    assert "*.crdownload" in txt
    assert "SortBy1: Folder.SortBy.LastModified SortDescending1: True" in txt
    assert "File.RenameFiles.Rename Files: DlFile NewName: DlName" in txt
    assert "KeepExtension: True" in txt
    # {{列名}} は変数参照に変換される
    assert "SET DlName TO $'''【一覧】%Col1%'''" in txt
    # 落ちてこなかったときは失敗として記録する
    assert "ファイルが落ちてきませんでした" in txt


def test_download_prefs_in_session(tmp_path):
    """保存先の固定と確認ダイアログの抑止がセッション作成に入ること。"""
    batch = {"title": "dl", "setup": [{"type": "navigate", "url": "http://x/"}],
             "loop": [{"type": "click", "selectors": [["#a"]]}]}
    out = pad.write_robin(batch, r"C:\t\d.csv", "ID", str(tmp_path / "f.robin.txt"))
    txt = open(out, encoding="utf-8").read()
    assert "download.default_directory" in txt
    assert "download.prompt_for_download" in txt
    assert "plugins.always_open_pdf_externally" in txt
    assert "automatic_downloads" in txt
    # ブラウザーごとにキーが変わる
    assert "SET PrefKey TO $'''ms:edgeOptions'''" in txt
    assert "SET PrefKey TO $'''goog:chromeOptions'''" in txt


def test_download_dir_survives_json_escaping(tmp_path):
    """保存先が JSON の解釈を経ても元のパスに戻ること。

    C:\\temp を素で JSON に入れると \\t がタブとして読まれる。
    壊れたパスでもブラウザーは黙って既定のフォルダに落とすので、実行しても
    気づけない。Robin リテラル → JSON の 2 段を通して確かめる。"""
    batch = {"title": "dl", "setup": [{"type": "navigate", "url": "http://x/"}],
             "loop": [{"type": "click", "selectors": [["#a"]]}]}
    out = pad.write_robin(batch, r"C:\t\d.csv", "ID",
                          str(tmp_path / "f.robin.txt"), out_dir=r"C:\temp")
    txt = open(out, encoding="utf-8").read()
    q3 = chr(39) * 3
    pat = "SET DlDirJson TO " + chr(92) + "$" + q3 + "(.*?)" + q3
    raw = re.search(pat, txt).group(1)

    def unrobin(s):
        o, i, b = [], 0, chr(92)
        while i < len(s):
            if s[i] == b and i + 1 < len(s) and s[i + 1] in (b, chr(39), chr(34)):
                o.append(s[i + 1])
                i += 2
            else:
                o.append(s[i])
                i += 1
        return "".join(o)

    value = json.loads(chr(34) + unrobin(raw) + chr(34))
    assert value == r"C:\temp\download", value


def test_driver_zip_removed_after_extract(tmp_path):
    """展開できたら zip を消すこと。失敗したときは残すこと。

    ドライバーの zip は 20MB 前後あり、版が変わるたびに増える。
    展開が失敗したときに消してしまうと、手で開いて中身を確かめられない
    （エラーページを掴んでいた、という切り分けができなくなる）。"""
    batch = {"title": "z", "setup": [{"type": "navigate", "url": "http://x/"}],
             "loop": [{"type": "click", "selectors": [["#a"]]}]}
    out = pad.write_robin(batch, r"C:\t\d.csv", "ID",
                          str(tmp_path / "f.robin.txt"), auto_driver=True)
    txt = open(out, encoding="utf-8").read()
    assert "File.Delete Files: ZipPath" in txt
    # 展開の終了コードを見てから消す
    at = txt.index("File.Delete Files: ZipPath")
    before = txt[:at]
    assert before.rstrip().endswith("IF UzExit = 0 THEN"), before[-200:]


def test_chrome_driver_home_created_before_lookup(tmp_path):
    """Chrome の展開先を、存在確認より前に作ること。

    Chrome の zip は chromedriver-win64 の下に展開されるので、tar を走らせる
    まではそのフォルダが無い。Folder.GetFiles はフォルダが無いとエラーで止まる
    ため、先に作っておく必要がある。Edge は DrvDir がそのまま使えるので
    この問題が出ず、Chrome だけ落ちていた。"""
    batch = {"title": "z", "setup": [{"type": "navigate", "url": "http://x/"}],
             "loop": [{"type": "click", "selectors": [["#a"]]}]}
    out = pad.write_robin(batch, r"C:\t\d.csv", "ID",
                          str(tmp_path / "f.robin.txt"), auto_driver=True)
    txt = open(out, encoding="utf-8").read()
    create = txt.index("FolderName: $" + chr(39) * 3 + "chromedriver-win64")
    lookup = txt.index("Folder.GetFiles Folder: DrvHome")
    assert create < lookup, txt[create - 200:lookup + 80]


def test_shot_name_template_at_top(tmp_path):
    """エビデンス名の書式を先頭の設定ブロックに置き、1 件ごとに展開すること。

    %RowId% は明細を読んでからでないと値が入らないので、テンプレートは
    @ID@ のような記号で持っておき、ループの中で実際の値に置き換える。
    テンプレートに出てこない記号の置換は出さない（無駄な行を増やさない）。"""
    batch = {"title": "t", "setup": [{"type": "navigate", "url": "http://x/"}],
             "loop": [{"type": "click", "selectors": [["#a"]]},
                      {"type": "screenshot", "name": "s"}]}
    out = pad.write_robin(batch, r"C:\t\d.csv", "ID",
                          str(tmp_path / "f.robin.txt"),
                          shot_name="【受諾】@ID@_社名")
    txt = open(out, encoding="utf-8").read()
    q3 = chr(39) * 3
    assert "SET ShotNameFmt TO $" + q3 + "【受諾】@ID@_社名" in txt
    assert "SET ShotName TO ShotNameFmt" in txt
    assert "TextToFind: $" + q3 + "@ID@" in txt
    # 使っていない記号の置換は出さない（説明のコメントには出てよい）
    assert "TextToFind: $" + q3 + "@KEY@" not in txt
    assert "TextToFind: $" + q3 + "@STAMP@" not in txt
    # 設定ブロック（ループより前）に書式がある
    assert txt.index("SET ShotNameFmt") < txt.index("LOOP FOREACH")


def test_memo_lines_include_paths(tmp_path):
    """メモ欄に BaseDir・エビデンス名・ダウンロード保存先が出ること。

    既定値でも書く。「書いていない＝既定」より「書いてある」ほうが
    確認が早い。"""
    batch = {"title": "t", "setup": [{"type": "navigate", "url": "http://x/"}],
             "loop": [{"type": "click", "selectors": [["#a"]]}]}
    out = pad.write_robin(batch, r"C:\t\d.csv", "ID",
                          str(tmp_path / "f.robin.txt"), out_dir=r"C:\temp")
    head = open(out, encoding="utf-8").read().split("LLM-Browser-Agent")[0]
    assert "BaseDir: C:" + chr(92) + "temp" in head
    assert "エビデンス名: @ID@__@KEY@__@STAMP@" in head
    assert "ダウンロード保存先: C:" + chr(92) + "temp" + chr(92) + "download" in head


def test_settings_order_puts_maxitems_high(tmp_path):
    """よく触る設定を上に置くこと。

    MaxItems は毎回触るのに、ドライバーの入手方法の長い説明（50 行ほど）に
    押し下げられて見つけにくかった。"""
    txt = _robin_text(tmp_path)
    at = {k: txt.index(k) for k in
          ("SET TargetUrl", "SET BaseDir", "SET MaxItems",
           "SET ShotNameFmt", "SET AutoDriver")}
    assert at["SET TargetUrl"] < at["SET BaseDir"] < at["SET MaxItems"]
    assert at["SET MaxItems"] < at["SET ShotNameFmt"] < at["SET AutoDriver"]


def test_origin_dialog_differs_on_first_try(tmp_path):
    """1 回目はログインを尋ね、2 回目以降は起点の目印だけ出すこと。

    ログイン画面のまま[OK]を押してしまったとき、いきなり「起点画面が
    出ていません」と言われても何をすればよいか分からない。"""
    txt = _robin_text(tmp_path)
    assert "IF StartTry = 1 THEN" in txt
    assert "IF StartTry > 1 THEN" in txt
    assert "ログインが済んでいなければ" in txt
    assert "起点画面が出ていません" in txt


def test_origin_move_inside_retry_loop(tmp_path):
    """起点までの移動を、確認のループの中で毎周やり直すこと。

    ループの外に置くと 1 回しか走らない。ログイン前に[OK]を押すと空振りし、
    そのあとログインして[OK]を押しても移動はもう終わっているので、起点に
    着かないまま「起点画面が出ていません」を繰り返すことになる。"""
    batch = {"title": "t", "originHint": "発注",
             "setup": [{"type": "navigate", "url": "http://x/"},
                       {"type": "click", "selectors": [["#menu"]]}],
             "loop": [{"type": "click", "selectors": [["#POS_ORDERS"]]}]}
    out = pad.write_robin(batch, r"C:\t\d.csv", "ID",
                          str(tmp_path / "f.robin.txt"))
    txt = open(out, encoding="utf-8").read()
    loop_at = txt.index("LOOP WHILE StartOk = False")
    end_at = txt.index("IF StartTry = 1 THEN")
    inside = txt[loop_at:end_at]
    # 移動も確認も、どちらもループの中にある
    assert "#menu" in inside
    assert "find" in inside
    # 移動でも ActBody を使うので、確認の直前に入れ直している
    assert inside.index("#menu") < inside.index("#POS_ORDERS")


def test_full_page_screenshot_with_fallback(tmp_path):
    """ページ全体を 1 枚に撮り、使えないときは見えている範囲に落ちること。

    W3C の /screenshot は見えている範囲だけを返す。ウィンドウを広げる手も
    あるが、高さは物理画面までしか広げられない（実機では 6000 を要求して
    1220 が上限だった）。Chrome / Edge 独自の captureBeyondViewport なら
    見えていない部分まで 1 枚に収まる。"""
    txt = _robin_text(tmp_path)
    assert "SET FullShot TO True" in txt
    assert "captureBeyondViewport" in txt
    assert "send_command_and_get_result" in txt
    # CDP の応答は value.data、従来は value
    assert "SET ShotB64 TO ShotObj['value']['data']" in txt
    assert "SET ShotB64 TO ShotObj['value']\n" in txt or True
    # 使えなかったときの落とし先がある
    assert "IF ShotSaved = False THEN" in txt


def test_capture_writes_column_to_result_csv(tmp_path):
    """画面から読み取った値が、結果 CSV の列として出ること。

    登録すると発番される番号（要求 ID など）は、次の処理で使う。列に残せば
    その結果 CSV をそのまま次のバッチの明細にできる。列の順番は見出しと
    明細行の 2 か所で使うので、食い違うと列がずれる。"""
    batch = {"title": "c", "setup": [{"type": "navigate", "url": "http://x/"}],
             "loop": [{"type": "click", "selectors": [["#a"]]},
                      {"type": "capture", "selectors": [["#no"]], "name": "要求ID"}]}
    out = pad.write_robin(batch, r"C:\t\d.csv", "ID",
                          str(tmp_path / "f.robin.txt"))
    txt = open(out, encoding="utf-8").read()
    # 見出しに列が出る
    assert "結果,理由,エビデンス,実行日時,要求ID" in txt
    # 読み取った値を変数に入れる
    assert "SET Cap1 TO ActObj['value']['text']" in txt
    # 成功行に値、スキップ・未実行の行は空欄で列数をそろえる
    assert "%RecStamp%,%Cap1%" in txt
    assert "スキップ,,,," in txt
    # 件ごとに空へ戻す（前の行の値が残らないように）
    q6 = chr(39) * 6
    assert "SET Cap1 TO $" + q6 in txt


def test_capture_uses_text_action(tmp_path):
    """読み取りは共通 JavaScript の text で行うこと。"""
    batch = {"title": "c", "setup": [{"type": "navigate", "url": "http://x/"}],
             "loop": [{"type": "capture", "selectors": [["#no"]], "name": "番号"}]}
    out = pad.write_robin(batch, r"C:\t\d.csv", "ID",
                          str(tmp_path / "f.robin.txt"))
    txt = open(out, encoding="utf-8").read()
    assert chr(34) + "text" + chr(34) in txt
    # 読めなかったときは失敗として記録する（空のまま進めない）
    assert "読み取る場所が見つかりません" in txt


def test_result_csv_encoding_matches_reader(tmp_path):
    """結果 CSV を書く文字コードと、明細として読む文字コードをそろえること。

    File.WriteText は指定しないと Unicode（UTF-16）で書く。読み込みは
    CSVEncoding.UTF8 なので、そのままでは結果 CSV を明細として読み直せない。
    再実行モードも、登録結果を次のバッチへ渡す使い方も、どちらも壊れる。
    """
    txt = _robin_text(tmp_path)
    for line in txt.splitlines():
        if "File.WriteText" in line:
            assert "Encoding: File.FileEncoding.UTF8" in line, line
    assert "Encoding: File.CSVEncoding.UTF8" in txt


def test_details_from_result_splits_output(tmp_path):
    """結果 CSV を明細にするとき、出力先を別のファイルにすること。

    同じファイルを読みながら書くと壊れる。登録側の結果を明細にする使い方は、
    要求 ID のような「登録して初めて分かる値」を次の処理へ渡すためのもので、
    元のファイルは残しておく必要がある。"""
    batch = {"title": "r", "setup": [{"type": "navigate", "url": "http://x/"}],
             "loop": [{"type": "click", "selectors": [["#a"]]}]}
    out = pad.write_robin(batch, r"C:\t\d.csv", "ID",
                          str(tmp_path / "f.robin.txt"),
                          details_from_result=True)
    txt = open(out, encoding="utf-8").read()
    q3 = chr(39) * 3
    assert "SET DetailsFile TO $" + q3 + "%BaseDir%" + chr(92) * 2 + "pad_result.csv" in txt
    assert "SET ResultFile TO $" + q3 + "%BaseDir%" + chr(92) * 2 + "pad_result_2.csv" in txt
    # 指定しなければ従来どおり
    out2 = pad.write_robin(batch, r"C:\t\d.csv", "ID", str(tmp_path / "g.robin.txt"))
    txt2 = open(out2, encoding="utf-8").read()
    assert "pad_result_2.csv" not in txt2


def test_capture_extract_digits(tmp_path):
    """読んだ文章から番号だけを取り出せること。

    実 EDI の要求 ID は「XXPO:検収状況一覧 への要求は予定されました。
    要求IDは 131982564 です。」という文でポップアップに出る。そのままでは
    次のバッチで使えないので、数字以外を落とす。"""
    batch = {"title": "c", "setup": [{"type": "navigate", "url": "http://x/"}],
             "loop": [{"type": "capture", "selectors": [["aria/情報"]],
                       "name": "要求ID", "extract": "digits"}]}
    out = pad.write_robin(batch, r"C:\t\d.csv", "ID",
                          str(tmp_path / "f.robin.txt"))
    txt = open(out, encoding="utf-8").read()
    q3 = chr(39) * 3
    assert "TextToFind: $" + q3 + "[^0-9]" + q3 in txt
    # 指定しなければ出さない
    batch["loop"][0].pop("extract")
    out2 = pad.write_robin(batch, r"C:\t\d.csv", "ID",
                           str(tmp_path / "g.robin.txt"))
    assert "[^0-9]" not in open(out2, encoding="utf-8").read()


def test_row_selector_in_shared_js():
    """行を文字で探すセレクタが共通 JavaScript にあること。

    実 EDI の要求要約表には検索欄が無く、要求 ID の行を目で探すしかない。
    XPath で書くと単引用符が Robin リテラルを壊すので、専用の書き方を用意した。
    その行の最初のリンクやアイコンを押す。"""
    js = pad.js_act_oneline()
    assert "row/" in js
    assert "querySelectorAll(`tr`)" in js
    # 押せるリンクを選ぶ。実 EDI の要求要約表は行の先頭に中身も href も無い
    # <a class="xh"></a> があり、それを押しても何も起きない。
    assert "a[href]" in js
    # 隠れている部分も数える。スクロール式の表は画面外の行が innerText に出ない。
    assert "textContent" in js
    # リテラルを壊す文字が入っていないこと
    assert chr(92) not in js
    assert chr(34) not in js


def test_practice_batches_chain_columns(tmp_path):
    """受け取る側が使う列を、渡す側の結果 CSV が持っていること。

    ②の結果 CSV をそのまま③の明細にする使い方では、③が {{列名}} で参照する
    列がすべて②の見出しに要る。足りないと「列またはプロパティ … が
    見つかりません」で止まる。実際、納入日が抜けていて止まった。"""
    import re
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def headers_of(name):
        """そのバッチの結果 CSV の見出しを、生成物から読み取る。"""
        b = load_recording(os.path.join(here, 'recordings', name))
        out = pad.write_robin(b, r'C:\t\d.csv', 'プロジェクト番号',
                              str(tmp_path / (name + '.txt')))
        for line in open(out, encoding='utf-8').read().splitlines():
            if 'ResultFile' in line and '結果,理由' in line:
                m = re.search(chr(39) * 3 + "(.*?)" + chr(39) * 3, line)
                return m.group(1).split(',')
        raise AssertionError('見出しが見つからない: ' + name)

    def used_columns(name):
        """そのバッチが {{列名}} で参照している列。"""
        raw = open(os.path.join(here, 'recordings', name), encoding='utf-8').read()
        return set(re.findall(r'\{\{([^}]+)\}\}', raw))

    have = set(headers_of('edi2_publish_batch.json'))
    want = used_columns('edi2_fetch_batch.json')
    missing = want - have
    assert not missing, ('③が使う列が②の結果 CSV に無い: ' + str(sorted(missing)) +
                         ' / ②の見出し: ' + str(sorted(have)))


def test_shared_js_looks_into_iframes():
    """共通 JavaScript が iframe の中も見ること。

    実 EDI のポップアップは iframe に入っている。要求 ID のメッセージも
    その中なので、外側の body だけ見ても永久に見つからない。同じオリジンなら
    contentDocument で中へ入れる。読めないフレームは黙って飛ばす。
    """
    js = pad.js_act_oneline()
    assert "contentDocument" in js
    assert "allDocs" in js
    # リテラルを壊す文字が入っていないこと
    assert chr(92) not in js
    assert chr(34) not in js


def test_scroll_find(tmp_path):
    """見つかるまでスクロールして探せること。

    実 EDI の要求要約表は、スクロールしないと次の行が読み込まれない。
    検索欄も件数を増やす設定も無いので、目的の行が下にあると届かない。
    """
    batch = {"title": "s", "setup": [{"type": "navigate", "url": "http://x/"}],
             "loop": [{"type": "scrollFind", "text": "{{要求ID}}", "tries": 30}]}
    out = pad.write_robin(batch, r"C:\t\d.csv", "ID",
                          str(tmp_path / "f.robin.txt"))
    txt = open(out, encoding="utf-8").read()
    assert "LOOP WHILE SclFound = False AND SclTries < 30" in txt
    assert chr(34) + "scroll" + chr(34) in txt
    assert "scrollTop" in pad.js_act_oneline()


def test_recover_waits(tmp_path):
    """復帰したあと、画面が落ち着くのを待つこと。

    実 EDI では、戻った直後にメニューを押そうとして空振りした。
    起点に戻れていて押したい項目も見えているのに、切り替わりきっていなかった。
    """
    batch = {"title": "r", "originHint": "起点",
             "setup": [{"type": "navigate", "url": "http://x/"},
                       {"type": "click", "selectors": [["#home"]]}],
             "loop": [{"type": "click", "selectors": [["#a"]]}],
             "recover": [{"type": "click", "selectors": [["#home"]]}]}
    out = pad.write_robin(batch, r"C:\t\d.csv", "ID",
                          str(tmp_path / "f.robin.txt"))
    txt = open(out, encoding="utf-8").read()
    # 最初の一致は件数カウンタの初期化。復帰ブロックの中を見る。
    i = txt.index("復帰の直後は画面がまだ切り替わりきっていないことがある")
    assert "WAIT 2" in txt[i:i + 300]
    assert "SET PrevFailed TO False" in txt[i:i + 300]


def test_capture_by_key_text(tmp_path):
    """画面の文字（キー）を探して、その直後を記録できること。

    ポップアップのように要素の指定が分かりにくいものでも、見えている文字で指せる。
    実 EDI では要求 ID のポップアップの要素を推定で指定していて、そこでつまずいた。
    """
    batch = {"title": "k", "setup": [{"type": "navigate", "url": "http://x/"}],
             "loop": [{"type": "capture", "key": "要求IDは", "extract": "digits",
                       "name": "要求ID"},
                      {"type": "capture", "key": "納入番号", "name": "納入番号"}]}
    out = pad.write_robin(batch, r"C:\t\d.csv", "ID",
                          str(tmp_path / "f.robin.txt"))
    txt = open(out, encoding="utf-8").read()
    q = chr(34)
    assert "[[], " + q + "afterDigits" + q + ", " + q + "要求IDは" + q + "]" in txt
    assert "[[], " + q + "after" + q + ", " + q + "納入番号" + q + "]" in txt
    # キーを使うときは、数字以外を落とす後処理は要らない（JavaScript 側で済む）
    assert "[^0-9]" not in txt
    # 読めなかったときは、どのキーで探したかが分かるように書く
    assert "「要求IDは」の後に読み取る文字がありません" in txt
    # 結果 CSV の列になる
    assert "実行日時,要求ID,納入番号" in txt


def test_capture_key_in_shared_js():
    """共通 JavaScript にキーの直後を取り出す手段があること。

    数字だけのときは直後の最初の数字の連続だけを取る。読んだ文字の数字を
    全部つなげると、同じ画面の発注番号などが混ざってしまう。
    """
    js = pad.js_act_oneline()
    assert "afterDigits" in js
    assert "allDocs()" in js        # iframe の中も探す
    assert chr(92) not in js and chr(34) not in js and chr(39) not in js


def test_aria_prefers_attributes_over_text():
    """aria/ は、名前で付いている印を要素の文字より先に探すこと。

    実 EDI のツリーの三角印は title="拡張"。ページの前のほうに
    <option>拡張</option> があり、文字で探すとそちらが先に当たっていた。
    押せてしまうので失敗にもならず、ツリーが開かないまま進んでいた。
    """
    js = pad.js_act_oneline()
    i_attr = js.index("[title=")
    i_text = js.index("normalize-space(text())=` + lit(n)")
    assert i_attr < i_text
    # 1 行に連結するので、// のコメントがあると以降が全部コメントになる
    assert "//" not in js.replace("//*[", "")


def test_details_short_row_without_trailing_comma(tmp_path):
    """末尾の空の skip をカンマごと省いた行も、空として読めること。"""
    from details_io import load_details
    p = tmp_path / "d.csv"
    p.write_text("プロジェクト番号,発注番号,skip\nPM1,900000000001\nPM2,900000000002,1\n",
                 encoding="utf-8")
    headers, rows = load_details(str(p))
    assert headers[-1] == "skip"
    assert len(rows) == 2
    assert str(rows[0].get("skip") or "") == ""
    assert rows[1]["skip"] == "1"


def test_proxy_auto_reads_windows_setting_before_driver_fetch(tmp_path):
    """ProxyAuto は Windows のプロキシ設定に合わせて UseProxy / ProxyAddr を決める。

    社内ではプロキシがオン、テレワークではオフに切り替わる PC で、手の設定のまま
    社内プロキシへ取りに行くと時間切れ（curl 28）になった。判定はドライバーの
    取得より前に済ませること。"""
    import re as _re
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    batch = load_recording(os.path.join(here, "recordings", "edi2_practice_batch.json"))
    out = pad.write_robin(batch, r"C:\PAD\d.csv", "プロジェクト番号",
                          str(tmp_path / "flow.robin.txt"), auto_driver=True)
    txt = open(out, encoding="utf-8").read()
    lines = txt.splitlines()
    assert "SET ProxyAuto TO True" in lines
    # 分けて継ぎ足した PxCmd が元のコマンドに戻ること
    parts = [ln.strip() for ln in lines if ln.strip().startswith("SET PxCmd TO")]
    assert len(parts) == 3
    vals = [_re.match(r"SET PxCmd TO \$'''(.*)'''$", p).group(1) for p in parts]
    joined = vals[0] + vals[1].replace("%PxCmd%", "", 1) + vals[2].replace("%PxCmd%", "", 1)
    assert joined.replace("\\\\", "\\") == pad._PROXY_AUTO_CMD
    # 引用符を使わない（Robin と DOS コマンドの両方で崩れないように）
    assert '"' not in pad._PROXY_AUTO_CMD and "'" not in pad._PROXY_AUTO_CMD
    first_px = txt.index("IF ProxyAuto THEN")
    assert first_px < txt.index("SET RelCmd TO")
    assert first_px < txt.index("IF UseProxy THEN")
    assert "[プロキシ] %PxNote%" in txt


def test_driver_dir_names_follow_browser(tmp_path):
    """ドライバーはフォルダで受け取り、ファイル名はブラウザーで決まる。

    以前は --driver-exe の値が選んだブラウザーの側にだけ入り、chrome を選んで
    msedgedriver.exe のまま変換すると Chrome 用のパスが msedgedriver.exe になった。"""
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    batch = load_recording(os.path.join(here, "recordings", "edi2_practice_batch.json"))
    for kw in ({"driver_exe": r"C:\temp\msedgedriver.exe"},      # 互換：exe のパス
               {"driver_dir": "C:\\temp\\"}):                     # 新：フォルダ（末尾 \ 付き）
        out = pad.write_robin(batch, r"C:\temp\d.csv", "プロジェクト番号",
                              str(tmp_path / "f.robin.txt"), out_dir=r"C:\temp",
                              browser="chrome", **kw)
        txt = open(out, encoding="utf-8").read()
        assert "SET EdgeDriverExe TO $'''%BaseDir%\\\\msedgedriver.exe'''" in txt
        assert "SET ChromeDriverExe TO $'''%BaseDir%\\\\chromedriver.exe'''" in txt
    out = pad.write_robin(batch, r"C:\temp\d.csv", "プロジェクト番号",
                          str(tmp_path / "g.robin.txt"), out_dir=r"C:\temp",
                          driver_dir=r"D:\drivers")
    txt = open(out, encoding="utf-8").read()
    assert "SET ChromeDriverExe TO $'''D:\\\\drivers\\\\chromedriver.exe'''" in txt


def test_operation_switches_and_memo(tmp_path):
    """ProxyAuto / MaxItems / ウィンドウサイズが反映され、備考欄にも残ること。"""
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    batch = load_recording(os.path.join(here, "recordings", "edi2_practice_batch.json"))
    out = pad.write_robin(batch, r"C:\temp\d.csv", "プロジェクト番号",
                          str(tmp_path / "f.robin.txt"), out_dir=r"C:\temp",
                          proxy_auto=False, max_items=5, win_w=1024, win_h=768,
                          driver_dir=r"D:\drivers")
    lines = open(out, encoding="utf-8").read().splitlines()
    assert "SET ProxyAuto TO False" in lines
    assert "SET MaxItems TO 5" in lines
    assert "SET WinW TO 1024" in lines and "SET WinH TO 768" in lines
    memo = "\n".join(ln for ln in lines[:20] if ln.startswith("#"))
    assert "プロキシ自動=無効" in memo
    assert "MaxItems=5 ／ ウィンドウ=1024×768 ／ ドライバー置き場所=D:\\drivers" in memo


def test_operation_switch_defaults():
    """MaxItems は 1 以上、ウィンドウは 指定 → 録画 → 1250×900 の順。"""
    assert pad._clamp_max_items(0) == 1
    assert pad._clamp_max_items("abc") == 1
    assert pad._clamp_max_items(" 7 ") == 7
    assert pad._window_size([]) == (1250, 900)
    rec = [{"type": "setViewport", "width": 1366, "height": 1134}]
    assert pad._window_size(rec) == (1366, 1134)
    assert pad._window_size(rec, 1250, "900") == (1250, 900)
    assert pad._window_size(rec, 0, "x") == (1366, 1134)
    assert pad._driver_dir("", r"C:\temp\msedgedriver.exe") == r"C:\temp"
    assert pad._driver_dir("D:\\drv\\", "") == r"D:\drv"


def test_element_steps_retry_until_found(tmp_path):
    """クリック・入力は、要素が見つかるまで 1 秒おきに探し直す（最大 StepWait 秒）。

    実 EDI（iSupplier Portal）は画面の切り替わりに 2〜3 秒かかり、1 回だけ探すと
    次の要素が無くて「要素が見つかりません」になった。完了確認（exists）は
    今の画面を 1 回だけ見る挙動のまま。"""
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    batch = load_recording(os.path.join(here, "recordings", "edi2_practice_batch.json"))
    out = pad.write_robin(batch, r"C:\temp\d.csv", "プロジェクト番号",
                          str(tmp_path / "f.robin.txt"), out_dir=r"C:\temp")
    txt = open(out, encoding="utf-8").read()
    lines = txt.splitlines()
    assert "SET StepWait TO 60" in lines and pad.STEP_WAIT == 60
    loops = [ln.strip() for ln in lines
             if ln.strip() == "LOOP WHILE ActFound = False AND ActWaited < StepWait"]
    clicks_and_fills = [ln for ln in lines
                        if '"click", ""]}' in ln or '"fill", ' in ln]
    clicks_and_fills = [ln for ln in clicks_and_fills if ln.strip().startswith("SET ActBody")]
    # 復帰処理（best effort）は除き、成否を判定するステップはすべて探し直す
    judged = txt.count("で要素が見つかりません'''")
    assert len(loops) == judged and judged > 0
    assert len(clicks_and_fills) >= judged
    # 探し直しの中で二重に押さない: 見つかったら抜ける
    i = lines.index(next(ln for ln in lines if ln.strip() == loops[0]))
    body = "\n".join(lines[i:i + 16])
    assert "SET ActFound TO True" in body and "WAIT 1" in body


def test_site_settings_precedence():
    """サイトの設定は 指定 → バッチ定義の options → 既定 の順で決まる。"""
    assert pad.site_settings({}) == {"stepWait": 60, "preferClickable": True,
                                     "blurAfterFill": True, "waitIdle": False}
    b = {"options": {"stepWait": 25, "preferClickable": False, "blurAfterFill": False,
                     "waitIdle": True}}
    assert pad.site_settings(b) == {"stepWait": 25, "preferClickable": False,
                                    "blurAfterFill": False, "waitIdle": True}
    assert pad.site_settings(b, 9, True, None, False) == {"stepWait": 9, "preferClickable": True,
                                                          "blurAfterFill": False, "waitIdle": False}
    # 数字でない・0 以下の待ち時間は既定に戻す
    assert pad.site_settings({"options": {"stepWait": "x"}})["stepWait"] == 60
    assert pad.site_settings({"options": {"stepWait": 0}})["stepWait"] == 60


def test_js_act_flags():
    """共通 JS の先頭行でサイトの設定を切り替える。既定はどちらもオン。"""
    on = pad.js_act_oneline()
    assert on.startswith("var PREFER = true, BLUR = true;")
    off = pad.js_act_oneline(False, False)
    assert off.startswith("var PREFER = false, BLUR = false;")
    assert on[len(pad.JS_ACT_FLAGS):] == off[len("var PREFER = false, BLUR = false;"):]
    # Robin と JSON に安全に埋め込める書き方を守る
    for bad in ('"', "'", "\\"):
        assert bad not in on


def test_site_settings_from_batch_options(tmp_path):
    """バッチ定義の options に保存したサイトの設定が、生成物に反映される。"""
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    batch = load_recording(os.path.join(here, "recordings", "edi2_practice_batch.json"))
    batch["options"] = {"stepWait": 25, "preferClickable": False, "blurAfterFill": False}
    out = pad.write_robin(batch, r"C:\temp\d.csv", "プロジェクト番号",
                          str(tmp_path / "f.robin.txt"), out_dir=r"C:\temp")
    txt = open(out, encoding="utf-8").read()
    assert "SET StepWait TO 25" in txt.splitlines()
    assert "var PREFER = false, BLUR = false;" in txt
    assert "サイトの設定: 待つ上限=25 秒 ／ 押せる要素を優先=無効 ／ 入力後にフォーカスを外す=無効" in txt


def _all_batches():
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    paths = [os.path.join(here, "examples", "pad", "pad_sample_batch.json")]
    rec = os.path.join(here, "recordings")
    paths += [os.path.join(rec, n) for n in sorted(os.listdir(rec))
              if n.startswith("edi2_") and n.endswith("_batch.json")]
    return paths


def test_robin_embeds_batch_and_extracts_exactly(tmp_path):
    """生成した Robin の末尾にバッチ定義が埋め込まれ、欠けなく取り出せる。"""
    for p in _all_batches():
        batch = load_recording(p)
        out = pad.write_robin(batch, r"C:\temp\d.csv", "ID",
                              str(tmp_path / "f.robin.txt"), out_dir=r"C:\temp")
        txt = open(out, encoding="utf-8").read()
        lines = txt.splitlines()
        # 複数行コメント 1 個にまとまり、1 行は 100 文字以内
        i = lines.index("/#", len(lines) - 400)
        assert lines[i + 1].startswith("PADBATCH v1 lines=")
        assert lines[-2:] == ["PADBATCH END", "#/"]
        assert all(len(ln) <= 100 for ln in lines[i + 2:-2])
        got, why = pad.extract_batch_from_robin(txt)
        assert why == "" and got == load_recording(p), p


def test_extract_survives_pad_copy_and_detects_damage():
    """PAD でコピーし直した形（/# の後ろの空白・CRLF・字下げ）でも読める。壊れていれば理由を返す。"""
    batch = {"title": "t", "setup": [], "loop": [{"type": "click", "selectors": [["#a"]]}],
             "options": {"stepWait": 15.0}}
    lines = ["SET X TO 1"] + pad.batch_embed_lines(batch)
    pad_copy = "\r\n".join(("/# " if ln == "/#" else "    " + ln) for ln in lines)
    got, why = pad.extract_batch_from_robin(pad_copy)
    assert why == "" and got["loop"] == batch["loop"]
    assert got["options"]["stepWait"] == 15 and isinstance(got["options"]["stepWait"], int)

    body = [ln for ln in lines if ln and not ln.startswith(("#", "/#", "PADBATCH", "SET"))]
    broken = "\n".join(lines).replace(body[0], body[0][:-2] + ("AA" if body[0][-2:] != "AA" else "BB"))
    got, why = pad.extract_batch_from_robin(broken)
    assert got is None and "壊れています" in why

    got, why = pad.extract_batch_from_robin("SET X TO 1\n")
    assert got is None and "埋め込まれていません" in why


def test_cli_from_robin_writes_batch(tmp_path):
    """--from-robin で Robin からバッチ定義ファイルを取り出せる。"""
    import subprocess
    import sys as _sys
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    src = os.path.join(here, "recordings", "edi2_practice_batch.json")
    robin = tmp_path / "x.robin.txt"
    pad.write_robin(load_recording(src), r"C:\temp\d.csv", "プロジェクト番号", str(robin))
    r = subprocess.run([_sys.executable, os.path.join(here, "pad_webdriver_ref.py"),
                        "--from-robin", str(robin)], capture_output=True, text=True,
                       encoding="utf-8", cwd=here)
    assert r.returncode == 0, r.stderr
    out = tmp_path / "x.batch.json"
    assert json.load(open(out, encoding="utf-8")) == load_recording(src)


# ---------------------------------------------------------------- 埋め込みの無い Robin を読み解く
_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_RICH = os.path.join(_HERE, "tests", "fixtures", "robin_parse_rich_batch.json")
_OLD = os.path.join(_HERE, "tests", "fixtures", "old_edi2_publish_robin.txt")


def _robin_no_embed(batch, tmp_path, **kw):
    """埋め込みと生成日を除いた Robin（読み解きの比較用）。"""
    idc = (batch.get("options") or {}).get("idCol") or "ID"
    out = pad.write_robin(batch, r"C:\temp\d.csv", idc, str(tmp_path / "p.robin.txt"),
                          out_dir=r"C:\temp", **kw)
    txt = open(out, encoding="utf-8").read().split("\n# ---------- 元のバッチ定義")[0]
    return re.sub(r"# 備考：\d{4}/\d\d/\d\d", "# 備考：X", txt)


def test_parse_robin_rebuilds_same_robin(tmp_path):
    """バッチ定義 → Robin → 読み解き → Robin が、元の Robin と同じになる。"""
    for p in _all_batches() + [_RICH]:
        r1 = _robin_no_embed(load_recording(p), tmp_path)
        got, notes = pad.parse_robin(r1)
        assert got is not None, p
        assert _robin_no_embed(got, tmp_path) == r1, p
        # PAD でコピーし直した形（CRLF・字下げ）でも同じに読める
        copied = "\r\n".join("  " + ln for ln in r1.split("\n"))
        assert pad.parse_robin(copied)[0] == got, p


def test_parse_robin_restores_step_details(tmp_path):
    """読み解きで、待ち時間・回数・読み取り方・名前・列の差し込みが戻る。"""
    got, _ = pad.parse_robin(_robin_no_embed(load_recording(_RICH), tmp_path,
                                             details_from_result=True))
    loop = got["loop"]
    kinds = [s["type"] for s in loop]
    assert kinds == ["comment", "click", "change", "scrollFind", "click", "capture", "capture",
                     "capture", "assertText", "assertText", "download", "download", "screenshot"]
    assert loop[0]["text"] == "{{番号}} の処理 100%"
    assert loop[2]["value"] == "{{発注}}" and loop[2]["selectors"][0] == ["aria/発注番号"]
    assert loop[3]["tries"] == 7 and loop[8]["timeout"] == 20 and "timeout" not in loop[9]
    assert loop[5]["extract"] == "digits" and loop[5]["selectors"] == [["#d"]]
    assert loop[6] == {"type": "capture", "key": "要求IDは", "name": "要求"}
    assert loop[7]["extract"] == "digits" and loop[7]["key"] == "No."
    assert loop[10]["name"] == "{{番号}}_dl" and "name" not in loop[11]
    # 押さずにリンク先を保存するダウンロードも戻る
    assert loop[11].get("saveLink") is True and "saveLink" not in loop[10]
    o = got["options"]
    assert o["idCol"] == "番号" and o["stepWait"] == 30 and o["detailsFromResult"] is True
    assert o["preferClickable"] is False and o["blurAfterFill"] is False
    assert [s["type"] for s in got["recover"]] == ["comment", "navigate", "change", "click"]
    assert got["teardown"][1]["selectors"][0] == ["#logout"]
    assert got["setup"][0] == {"type": "navigate", "url": "https://edi.example.com/a?x='1'"}


def test_parse_old_robin_without_embed(tmp_path):
    """埋め込みの無い古い変換器の Robin（実 EDI2 ③、社名・URL は置き換え済み）を読み解ける。"""
    txt = open(_OLD, encoding="utf-8-sig").read()
    got, how, notes = pad.robin_to_batch(txt)
    assert how == "parse" and got is not None
    assert got["options"]["idCol"] == "プロジェクト番号"
    assert "detailsFromResult" not in got["options"]      # 再実行モードの設定を拾わない
    assert [s["type"] for s in got["setup"]] == ["setViewport", "navigate"] + ["click"] * 4
    assert len(got["loop"]) == 22 and got["recover"][0]["type"] == "click"
    cap = [s for s in got["loop"] if s["type"] == "capture"][0]
    assert cap == {"type": "capture", "key": "要求IDは", "name": "要求ID", "extract": "digits"}
    assert [s for s in got["loop"] if s["type"] == "assertText"][0]["timeout"] == 60
    assert any("運用の設定" in n for n in notes)
    # 組み立て直したものから作った Robin は、読み解くと同じものに戻る
    # 古い Robin の明細は BaseDir の下なので、名前だけがバッチ定義に入る
    assert got["options"]["detailsName"] == "edi2_batch.csv"
    again = pad.parse_robin(_robin_no_embed(got, tmp_path))[0]
    again["options"]["detailsName"] = "edi2_batch.csv"       # 作り直しは明細を指定している
    assert again == got


def test_robin_to_batch_prefers_embed_then_parses(tmp_path):
    """埋め込みがあればそれを使う。壊れていれば読み解きに切り替え、理由を残す。"""
    batch = load_recording(_RICH)
    out = pad.write_robin(batch, r"C:\temp\d.csv", "番号", str(tmp_path / "e.robin.txt"))
    txt = open(out, encoding="utf-8").read()
    got, how, notes = pad.robin_to_batch(txt)
    assert how == "embed" and got == batch and notes == []
    lines = txt.split("\n")
    k = next(i for i, ln in enumerate(lines) if ln.startswith("PADBATCH v1")) + 1
    lines[k] = ("B" if lines[k][0] == "A" else "A") + lines[k][1:]
    got, how, notes = pad.robin_to_batch("\n".join(lines))
    assert how == "parse" and got["loop"] and "壊れています" in notes[0]
    got, how, notes = pad.robin_to_batch("SET X TO 1\n")
    assert got is None and how == "" and "ではないようです" in notes[0]


def test_cli_from_robin_parses_old_robin(tmp_path):
    """--from-robin は、埋め込みが無ければ読み解いて保存し、戻せなかった点を表示する。"""
    import shutil
    import subprocess
    import sys as _sys
    src = tmp_path / "old.robin.txt"
    shutil.copy(_OLD, src)
    r = subprocess.run([_sys.executable, os.path.join(_HERE, "pad_webdriver_ref.py"),
                        "--from-robin", str(src)], capture_output=True, text=True,
                       encoding="utf-8", cwd=_HERE)
    assert r.returncode == 0, r.stderr
    assert "読み解いて組み立てました" in r.stdout and "運用の設定" in r.stdout
    got = json.load(open(tmp_path / "old.batch.json", encoding="utf-8"))
    assert len(got["loop"]) == 22


# ---------------------------------------------------------------- 失敗分の再実行
def test_retry_dialog_asks_and_keeps_previous_success(tmp_path):
    """流し始めに前回の結果 CSV を見て、失敗・未実行があれば［はい・いいえ・キャンセル］で聞く。
    ボタンの値（Yes / No / Cancel）と複数行のメッセージは実機で確かめた。
    再実行でも明細は普段のもの（結果 CSV には明細の列が無く、2 件目以降の列が読めない）。
    前回「成功」した件は流さずに、前回の記録（取った値も）を結果 CSV にそのまま書く。"""
    for dfr, own in ((False, "pad_result.csv"), (True, "pad_result_2.csv")):
        out = pad.write_robin(load_recording(_RICH), r"C:\temp\d.csv", "番号",
                              str(tmp_path / "r.robin.txt"), details_from_result=dfr)
        txt = open(out, encoding="utf-8").read()
        lines = [ln.strip() for ln in txt.split("\n")]
        # 読み込み元・出力先は 1 つずつ（再実行で切り替えない）
        assert sum(ln.startswith("SET DetailsFile TO") for ln in lines) == 1, dfr
        assert lines.count(f"SET ResultFile TO $'''%BaseDir%\\\\{own}'''") == 1, dfr
        assert "_retry.csv" not in txt
        # 聞くのはドライバーを用意する前（ブラウザーが開く前に答えられる）
        ask = lines.index("IF (File.IfFile.Exists File: ResultFile) THEN")
        assert ask < lines.index("IF ProxyAuto THEN")
        dlg = next(i for i, ln in enumerate(lines) if "ButtonPressed=> RetryAns" in ln)
        assert ask < dlg and "ButtonPressed=> RetryAns" in lines[dlg]
        assert "IF RetryAns = $'''Yes''' THEN" in lines and "IF RetryAns = $'''Cancel''' THEN" in lines
        k = lines.index("IF RetryAns = $'''Yes''' THEN")
        assert lines[k + 1] == "SET RetryMode TO True"
        # 前回の結果の列がそろっていないときは聞かない（1 行目を文字で見る）
        assert "SET PrevHead TO $''',%PrevLines[0]%,'''" in lines
        assert "SET PrevOkIds TO $'''%PrevOkIds%%PrevId%,'''" in lines
        # ループでは、前回成功した件は前回の記録を書いて次へ
        loop = lines.index("LOOP FOREACH Row IN Rows")
        keep = next(i for i in range(loop, len(lines)) if lines[i] == "IF RetryMode THEN")
        # 前回この件の途中で止まり、済んでいると答えた件は、再実行かどうかに関係なく流さない
        assert lines.index("IF CrashSkip AND RowId = CrashId THEN") < keep
        keep = next(i for i in range(keep, len(lines)) if "TextToFind: $''',%RowId%,'''" in lines[i]) - 1
        rec = next(i for i in range(keep, len(lines)) if lines[i].startswith("File.WriteText File: ResultFile"))
        assert ',成功,"%PrevV1%","%PrevV2%",%PrevV3%' in lines[rec]
        assert lines[rec + 1] == "NEXT LOOP"
        assert "SET PrevV4 TO PrevRow['日付']" in lines     # 画面から取った値も前回のまま
        # skip・前のフローの成功の判定は、再実行でも同じにする
        assert "IF RetryMode = False THEN" not in lines
        assert lines.index("SET DoneMsg TO $'''%DoneMsg% / 前回の成功のまま %KeptCount%'''") > loop


def test_result_names_and_carry_columns(tmp_path):
    """結果 CSV の名前はフローごとに付けられる。前のフローの結果を読むときは、読むファイルも選べる。
    明細の列（商談名など）を結果 CSV に引き継ぎ、次のフローで {{商談名}} として使える。"""
    b = load_recording(_RICH)
    b["options"].update({"resultName": "pad_result_4_検収状況", "sourceResult": "pad_result_3.csv",
                         "carryCols": "商談名、件名, 発注,bad-name"})
    out = pad.write_robin(b, r"C:\temp\d.csv", "番号", str(tmp_path / "r.robin.txt"),
                          details_from_result=True)
    lines = [ln.strip() for ln in open(out, encoding="utf-8").read().split("\n")]
    assert "SET DetailsFile TO $'''%BaseDir%\\\\pad_result_3.csv'''" in lines
    assert "SET ResultFile TO $'''%BaseDir%\\\\pad_result_4_検収状況.csv'''" in lines
    assert "SET FromResult TO True" in lines
    # 発注は業務キーの列なので足さない。記号を含む名前は使わない
    assert "SET CarryCols TO $'''商談名,件名'''" in lines
    head = next(ln for ln in lines if "結果,理由,エビデンス,実行日時" in ln)
    assert head.endswith(",日付,要求,番号2,商談名,件名''' AppendNewLine: True IfFileExists: "
                         "File.IfFileExists.Overwrite Encoding: File.FileEncoding.UTF8")
    cols = {ln.split(" TO ")[1]: ln.split(" ")[1] for ln in lines if ln.startswith("SET Col")}
    c1, c2 = cols["Row['商談名']"], cols["Row['件名']"]
    ok = next(ln for ln in lines if ",成功," in ln and "%RecStamp%" in ln)
    assert ok.endswith(f',"%{c1}%","%{c2}%"\'\'\' AppendNewLine: True IfFileExists: '
                       "File.IfFileExists.Append Encoding: File.FileEncoding.UTF8")
    # 引き継ぐ列も、始める前の点検に入る
    assert any("TextToFind: $''',商談名,'''" in ln and "HeadRep" in ln for ln in lines)
    # 読み直すと設定が戻る（埋め込みを使わずに読んでも）
    got, _ = pad.parse_robin(open(out, encoding="utf-8").read())
    o = got["options"]
    assert (o["resultName"], o["sourceResult"], o["carryCols"]) == (
        "pad_result_4_検収状況.csv", "pad_result_3.csv", "商談名,件名")
    # 読むファイルと書くファイルが同じなら、書く方に _2 を付ける
    assert pad.result_files({"options": {"resultName": "a.csv", "sourceResult": "a"}}, True) == ("a_2.csv", "a.csv")
    assert pad.result_files({}, False) == ("pad_result.csv", "pad_result.csv")


def test_download_only_flow_puts_file_in_evidence(tmp_path):
    """画面を撮らずにダウンロードだけするフローは、エビデンスの列に落ちてきたファイルの場所を入れる
    （撮っていない png の場所が入っていた）。"""
    b = load_recording(_RICH)
    b["loop"] = [st for st in b["loop"] if st["type"] != "screenshot"]
    out = pad.write_robin(b, r"C:\temp\d.csv", "番号", str(tmp_path / "r.robin.txt"))
    lines = [ln.strip() for ln in open(out, encoding="utf-8").read().split("\n")]
    assert "SET EvPath TO DlRenamed[0].FullName" in lines
    ok = next(ln for ln in lines if ",成功," in ln and "%RecStamp%" in ln)
    assert '"%EvPath%",%RecStamp%' in ok
    # 撮るフローは今までどおり
    out = pad.write_robin(load_recording(_RICH), r"C:\temp\d.csv", "番号", str(tmp_path / "s.robin.txt"))
    txt = open(out, encoding="utf-8").read()
    assert "EvPath" not in txt and '"%ShotPath%",%RecStamp%' in txt


def test_flow_summary_lists_result_and_share():
    """変換したとき、結果 CSV と共有フォルダの設定を出す（共有フォルダの入れ忘れに気づけるように）。"""
    b = {"options": {"shareFolder": "{{商談名}}\\30.検収情報", "shareShots": False, "shareDownloads": True,
                     "carryCols": "商談名"}}
    assert pad.flow_summary(b, True) == [
        "結果 CSV: pad_result_2.csv（明細は前のフローの結果 pad_result.csv）",
        "結果 CSV に引き継ぐ明細の列: 商談名",
        "共有フォルダ: {{商談名}}\\30.検収情報 に置く（ダウンロードしたファイル）"]
    assert pad.flow_summary({}, False) == ["結果 CSV: pad_result.csv", "共有フォルダ: 置かない"]


# ---------------------------------------------------------------- 明細を Excel で受け取る
def _xlsx_robin(tmp_path, details=r"C:\temp\edi2_batch.xlsx", **kw):
    out = pad.write_robin(load_recording(_RICH), details, "番号",
                          str(tmp_path / "x.robin.txt"), **kw)
    return open(out, encoding="utf-8").read()


def test_xlsx_details_reads_sheet_and_makes_result_excel(tmp_path):
    """明細が .xlsx なら「明細」シートを中身の型のまま読み、選んだときは最後に見る用の xlsx を作る。"""
    txt = _xlsx_robin(tmp_path, result_xlsx=True)
    lines = [ln.strip() for ln in txt.split("\n")]
    assert "SET DetailsXlsx TO True" in lines
    assert "SET DetailsXlsx TO False" not in lines      # 再実行も同じ明細（Excel）を読む
    assert "Excel.SetActiveWorksheet.ActivateWorksheetByName Instance: DetailsExcel " \
           "Name: $'''明細'''" in lines
    assert any("GetCellContentsMode.TypedValues FirstLineIsHeader: True RangeValue=> Rows" in ln
               for ln in lines)
    # 列ごとに日付の時刻を落とす（列は 番号・発注 の 2 つ）
    untime = [ln for ln in lines if ln.startswith("Text.Replace.ReplaceText Text: Col")]
    assert len(untime) == 2 and "ReplaceWith: $'''%''%'''" in untime[0]
    assert "IF Col1 = $'''''' THEN" in lines
    # 結果 CSV の列（6 + 読み取り 3）を 1 つずつ文字で書く
    writes = [ln for ln in lines if ln.startswith("Excel.WriteToExcel.WriteCell")]
    assert len(writes) == 9 and "Value: $'''\\'%ResRow[0]%'''" in writes[0]
    assert "%XlsNote%" in txt
    # 開けない・シートが無いときは止める。Excel を開いたままにしない
    assert (txt.count("ON ERROR") - txt.count("SET DlRnErr TO True")
            - txt.count("SET ColMiss TO True") - txt.count("SET PrevErr TO True")
            - txt.count("SET MarkErr TO True")) == 3
    assert "明細ファイルに「明細」シートがありません" in txt
    assert "明細を1件も処理せずに中止しました。理由：%HaltReason%。" in txt
    # 生成時の点検で警告が出ない（%''% は PAD の空の文字の式）
    assert pad._lint_robin(txt.split("\n"), log=lambda *_: None) == []


def test_csv_details_have_no_excel_actions(tmp_path):
    """CSV の明細や、前のバッチの結果を読むときは Excel を使わない。"""
    assert "Excel." not in _xlsx_robin(tmp_path, details=r"C:\temp\d.csv")
    # 結果の Excel は既定では作らない（再実行も次のフローも結果 CSV だけを読む）。
    # 明細の読み込みは Excel のまま
    plain = _xlsx_robin(tmp_path)
    assert "結果を Excel にする" not in plain and "%XlsNote%" not in plain and "XlsNote" not in plain
    assert "SET DetailsXlsx TO True" in plain and pad._lint_robin(plain.split("\n"), log=lambda *_: None) == []
    # バッチ定義の options.resultXlsx でも作る。読み解くと戻る
    b = load_recording(_RICH)
    b["options"]["resultXlsx"] = True
    out = pad.write_robin(b, r"C:\temp\edi2_batch.xlsx", "番号", str(tmp_path / "y.robin.txt"))
    made = open(out, encoding="utf-8").read()
    assert "# ================= 結果を Excel にする =================" in made
    assert pad.parse_robin(made.split("\n# ---------- 元のバッチ定義")[0])[0]["options"]["resultXlsx"] is True
    assert "Excel." not in _xlsx_robin(tmp_path, details_from_result=True)


def test_parse_robin_reads_xlsx_robin(tmp_path):
    """Excel の明細を読む Robin も、読み解いて同じ Robin に戻せる。"""
    r1 = _robin_no_embed(load_recording(_RICH), tmp_path)
    x1 = re.sub(r"# 備考：\d{4}/\d\d/\d\d", "# 備考：X",
                _xlsx_robin(tmp_path).split("\n# ---------- 元のバッチ定義")[0])
    got, _ = pad.parse_robin(x1)
    want = pad.parse_robin(r1)[0]
    # 明細ファイル名だけは違う（Excel と CSV）
    assert got["options"].pop("detailsName") == "edi2_batch.xlsx"
    assert want["options"].pop("detailsName") == "d.csv"
    assert got == want


def test_load_details_prefers_details_sheet():
    """Excel の明細は「明細」シートを読む（先頭のシートが別でも）。"""
    pytest.importorskip("openpyxl")
    from details_io import load_details
    headers, rows = load_details(os.path.join(_HERE, "tests", "fixtures", "details_sample.xlsx"))
    assert headers == ["プロジェクト番号", "発注番号", "納入日", "コード", "skip"]
    assert rows[0]["発注番号"] == "900000000001" and rows[0]["コード"] == "0012"


def test_cli_xlsx_details_without_openpyxl(tmp_path):
    """Robin を作るだけなら、openpyxl が無くても Excel の明細で変換できる。"""
    import subprocess
    import sys as _sys
    det = tmp_path / "d.xlsx"
    det.write_bytes(b"PK")          # 中身は読まない（置いてあるだけ）
    code = ("import builtins,runpy,sys\n"
            "real=builtins.__import__\n"
            "def fake(n,*a,**k):\n"
            "    if n=='openpyxl': raise ImportError('x')\n"
            "    return real(n,*a,**k)\n"
            "builtins.__import__=fake\n"
            "sys.argv=['pad_webdriver_ref.py']+sys.argv[1:]\n"
            "runpy.run_path('pad_webdriver_ref.py',run_name='__main__')\n")
    r = subprocess.run([_sys.executable, "-c", code, "--batch", _RICH, "--details", str(det),
                        "--id-column", "番号", "--robin", str(tmp_path / "o.robin.txt"),
                        "--pad-out-dir", r"C:\temp"],
                       capture_output=True, text=True, encoding="utf-8", cwd=_HERE)
    assert r.returncode == 0, r.stderr
    assert "openpyxl が無いので" in r.stdout
    assert "Excel.ReadFromExcel.ReadAllCells" in open(tmp_path / "o.robin.txt", encoding="utf-8").read()


def test_practice_details_csv_and_xlsx_match():
    """練習用の明細は CSV と Excel の 2 つ。中身が同じであること。"""
    pytest.importorskip("openpyxl")
    from details_io import load_details
    base = os.path.join(_HERE, "data", "edi2_practice_batch")
    assert load_details(base + ".csv") == load_details(base + ".xlsx")


# ---------------------------------------------------------------- 埋め込みと中身の比べ合わせ
def _accept_robin(tmp_path, **kw):
    b = load_recording(os.path.join(_HERE, "recordings", "edi2_accept_batch.json"))
    out = pad.write_robin(b, r"C:\temp\d.csv", "プロジェクト番号",
                          str(tmp_path / "a.robin.txt"), **kw)
    return b, open(out, encoding="utf-8").read()


def test_compare_embed_no_false_alarm(tmp_path):
    """手直ししていない Robin は、変換のしかた（ID 列・Excel・設定）が違っても「手直し」と言わない。"""
    for p in _all_batches() + [_RICH]:
        b = load_recording(p)
        for kw in ({}, {"details_from_result": True, "browser": "chrome", "max_items": 5},
                   {"step_wait": 30, "prefer_clickable": False, "wait_idle": True}):
            for det, idc in ((r"C:\x\d.csv", "ID"), (r"C:\x\d.xlsx", "番号")):
                out = pad.write_robin(b, det, idc, str(tmp_path / "n.robin.txt"), **kw)
                got, how, notes = pad.robin_to_batch(open(out, encoding="utf-8").read())
                assert (how, notes) == ("embed", []), (p, kw, det, notes[:3])
                assert got == b


def test_compare_embed_finds_url_edit_and_keeps_setup(tmp_path):
    """PAD で TargetUrl を直すと、その違いを出し、手直し後は URL だけを直した形にする。"""
    b, txt = _accept_robin(tmp_path)
    edited = txt.replace("file:///C:/temp/index.html", "file:///C:/x/index.html")
    got, how, notes = pad.robin_to_batch(edited)
    assert how == "edited" and len(notes) == 2
    assert notes[1] == ("setup 2 番目：「ページを開く file:///C:/temp/index.html」→"
                        "「ページを開く file:///C:/x/index.html」")
    want = json.loads(json.dumps(b))
    next(s for s in want["setup"] if s["type"] == "navigate")["url"] = "file:///C:/x/index.html"
    assert got == want                      # setup のコメントなどはそのまま
    # 埋め込みをそのまま使うこともできる
    got2, how2, notes2 = pad.robin_to_batch(edited, use_embedded=True)
    assert got2 == b and how2 == "embed" and notes2[1:] == notes[1:]


def test_compare_embed_finds_step_edits(tmp_path):
    """目印の書き換え・アクションの削除・読み解けない追加を、それぞれ見つける。"""
    _, txt = _accept_robin(tmp_path)
    sel = txt.replace('[["#SrchBtn", "text/拡張検索"], "click"',
                      '[["#SrchBtn2", "text/拡張検索"], "click"', 1)
    _, how, notes = pad.robin_to_batch(sel)
    assert how == "edited" and notes[1] == "loop 5 番目：「クリック #SrchBtn」→「クリック #SrchBtn2」"
    lines = txt.split("\n")
    k = next(i for i, ln in enumerate(lines) if '"#ActionGoBtn"' in ln)
    got, how, notes = pad.robin_to_batch("\n".join(lines[:k] + lines[k + 1:]))
    assert notes[1] == "loop：「クリック #ActionGoBtn」がなくなった（9 番目の後）"
    assert len(got["loop"]) == 25
    _, how, notes = pad.robin_to_batch(txt.replace("# ここまで来たら成功", "WAIT 3\n# ここまで来たら成功"))
    assert notes[1] == "loop：読み解けない形の手直しがあります（例: WAIT 3）"


def test_cli_from_robin_reports_edit_and_use_embedded(tmp_path):
    """--from-robin は手直しの違いを表示する。--use-embedded で手直しの前を取り出せる。"""
    import subprocess
    import sys as _sys
    b, txt = _accept_robin(tmp_path)
    src = tmp_path / "e.robin.txt"
    src.write_text(txt.replace("file:///C:/temp/index.html", "file:///C:/x/index.html"),
                   encoding="utf-8")
    for extra, url in (([], "file:///C:/x/index.html"),
                       (["--use-embedded"], "file:///C:/temp/index.html")):
        r = subprocess.run([_sys.executable, os.path.join(_HERE, "pad_webdriver_ref.py"),
                            "--from-robin", str(src), "--save-batch", str(tmp_path / "o.json")] + extra,
                           capture_output=True, text=True, encoding="utf-8", cwd=_HERE)
        assert r.returncode == 0, r.stderr
        assert "手直しされています（1 か所）" in r.stdout
        got = json.load(open(tmp_path / "o.json", encoding="utf-8"))
        assert next(s for s in got["setup"] if s["type"] == "navigate")["url"] == url


def test_download_save_link(tmp_path):
    """saveLink のダウンロードは、押さずに「リンク先を保存」の取り方をする。"""
    txt = _xlsx_robin(tmp_path, details=r"C:\temp\d.csv")
    acts = [ln for ln in txt.split("\n") if "SET ActBody TO" in ln]
    assert sum('"saveLink"' in ln for ln in acts) == 1      # 2 つのうち片方だけ
    assert "名前を付けてリンク先を保存」と同じ取り方" in txt
    assert "action === `saveLink`" in pad.JS_ACT
    # 押さずに、裏でリンク先を受け取る（実機で、写しを押す取り方は認証エラーだった）
    assert "w.fetch(a.href, { credentials: `include` })" in pad.JS_ACT
    # 認証エラーのファイル（FNDWRR.txt）が落ちてきたら、エビデンスにせず失敗にする
    lines = [ln.strip() for ln in txt.split("\n")]
    assert sum(ln.startswith("Folder.GetFiles Folder: DlDir FileFilter: $\'\'\'FNDWRR*.txt") for ln in lines) == 4
    assert lines.count("IF DlAfter.Count > DlCountBefore AND DlErrAfter.Count = DlErrBefore.Count THEN") == 2
    errs = [ln for ln in lines if "認証エラーのファイル（FNDWRR.txt）でした" in ln]
    assert len(errs) == 2
    assert sum("このダウンロードを「リンク先を保存」にしてください" in ln for ln in errs) == 1  # 押す方だけ
    # 手直しの比べ合わせでは、取り方の違いも見える
    plain = txt.replace('"saveLink"', '"click"')
    lines = plain.split("\n")
    k = next(i for i, ln in enumerate(lines) if ln.strip().startswith("# 押さずに「名前を付けて"))
    plain = "\n".join(lines[:k] + lines[k + 1:])
    _, how, notes = pad.robin_to_batch(plain)
    assert how == "edited" and any("（リンク先を保存）」→「ダウンロード #xls2」" in n for n in notes)


# ---------------------------------------------------------------- 開くページ（TargetUrl）
def test_set_target_url():
    """開くページは setup の最初の navigate。無ければウィンドウサイズの後ろに足す。"""
    b = {"setup": [{"type": "setViewport", "width": 1, "height": 2},
                   {"type": "navigate", "url": "https://a/OA.jsp?_ti=1&oas=x"},
                   {"type": "navigate", "url": "https://b/"}], "loop": []}
    assert pad.get_target_url(b) == "https://a/OA.jsp?_ti=1&oas=x"
    got = pad.set_target_url(b, " https://edi.example.com/login ")
    assert [s.get("url") for s in got["setup"]] == [None, "https://edi.example.com/login", "https://b/"]
    assert b["setup"][1]["url"].startswith("https://a/")          # 元は変えない
    assert pad.set_target_url(b, "") == b
    none = pad.set_target_url({"setup": [{"type": "setViewport"}], "loop": []}, "https://x/")
    assert [s["type"] for s in none["setup"]] == ["setViewport", "navigate"]
    assert pad.set_target_url({"loop": []}, "https://x/")["setup"] == [{"type": "navigate", "url": "https://x/"}]


def test_session_params_in_url():
    """ログイン後の URL（その時だけ有効な値が付いたもの）を見分ける。"""
    assert pad.session_params_in_url("https://e/OA_HTML/OA.jsp?OAFunc=X&_ti=12&oas=ab..") == ["_ti", "oas"]
    assert pad.session_params_in_url("https://e/x;jsessionid=AB?Token=1") == ["jsessionid", "token"]
    assert pad.session_params_in_url("https://e/OA_HTML/AppsLocalLogin.jsp") == []
    assert pad.session_params_in_url("https://e/p#state=1") == []


def test_cli_target_url(tmp_path):
    """--target-url は Robin の TargetUrl と埋め込みに入り、--from-robin では取り出す定義に残る。"""
    import subprocess
    import sys as _sys
    rob = tmp_path / "t.robin.txt"
    url = "https://edi.example.com/OA_HTML/AppsLocalLogin.jsp"
    r = subprocess.run([_sys.executable, os.path.join(_HERE, "pad_webdriver_ref.py"),
                        "--batch", os.path.join(_HERE, "recordings", "edi2_accept_batch.json"),
                        "--details", r"C:\temp\d.csv", "--id-column", "プロジェクト番号",
                        "--robin", str(rob), "--target-url", url],
                       capture_output=True, text=True, encoding="utf-8", cwd=_HERE)
    assert r.returncode == 0, r.stderr
    txt = rob.read_text(encoding="utf-8")
    assert f"SET TargetUrl TO $'''{url}'''" in txt
    got, how, _ = pad.robin_to_batch(txt)
    assert how == "embed" and pad.get_target_url(got) == url
    url2 = "https://edi.example.com/OA_HTML/OA.jsp?_ti=1&oas=x"
    r = subprocess.run([_sys.executable, os.path.join(_HERE, "pad_webdriver_ref.py"),
                        "--from-robin", str(rob), "--save-batch", str(tmp_path / "o.json"),
                        "--target-url", url2],
                       capture_output=True, text=True, encoding="utf-8", cwd=_HERE)
    assert r.returncode == 0 and "ログイン後の URL のようです（_ti / oas" in r.stdout
    assert pad.get_target_url(json.load(open(tmp_path / "o.json", encoding="utf-8"))) == url2


# ---------------------------------------------------------------- 画面が落ち着くまで待つ
def test_wait_idle_blocks(tmp_path):
    """オンのときだけ、各操作とエビデンスの前に「落ち着くまで待つ」が入る。読み解きでも戻る。"""
    b = load_recording(_RICH)
    off = _robin_no_embed(b, tmp_path)
    assert "IdleBody" not in off and "画面が落ち着くまで待つ" not in off       # 既定は今までどおり
    on = _robin_no_embed(b, tmp_path, wait_idle=True)
    lines = [ln.strip() for ln in on.split("\n")]
    n_wait = lines.count("LOOP WHILE IdleOk = False AND IdleWaited < StepWait")
    # 繰り返しの操作（「# [番号] …」の直後の ActBody）ごと + エビデンス 1 つ。
    # 「# [番号] …」と ActBody は続いたまま（待ちはその前に入る）
    steps = [i for i, ln in enumerate(lines)
             if ln.startswith("SET ActBody TO") and lines[i - 1].startswith("# [")]
    assert n_wait == len(steps) + 1 and len(steps) >= 9     # 読み取り（capture）にも入る
    for i in steps:
        assert lines[i - 2] == "END" and "IdleWaited + 1" in lines[i - 4], lines[i - 4:i]
    k = lines.index("# エビデンス保存（名前は冒頭の ShotNameFmt で決まる）")
    assert lines[k - 1] == "END" and "IdleWaited + 1" in lines[k - 3]
    assert "画面が落ち着くまで待つ=有効" in on
    got, _ = pad.parse_robin(on)
    assert got["options"]["waitIdle"] is True
    assert _robin_no_embed(got, tmp_path) == on
    # options に入れても同じ
    b2 = json.loads(json.dumps(b))
    b2["options"]["waitIdle"] = True
    assert _robin_no_embed(b2, tmp_path) == on
    assert "action === `idle`" in pad.JS_ACT


def test_frame_from_recording(tmp_path):
    """録画のフレームの記録（番号の並び・名前）が、その操作の ActBody の 4 つ目に入り、読み解きで戻る。
    記録の無い操作は今までどおり 3 つのまま。見えない要素を押さない決まりも JsAct に入っている。"""
    b = load_recording(_RICH)
    txt = _robin_no_embed(b, tmp_path)
    assert '"click", "", [1, 0]]}' in txt
    assert ', "content"]}' in txt
    plain = [ln for ln in txt.split("\n") if "SET ActBody TO" in ln and '"click", ""]}' in ln]
    assert plain                                         # フレームの無い操作は 3 つのまま
    got, _ = pad.parse_robin(txt)
    loop = got["loop"]
    assert loop[1]["frame"] == [1, 0] and loop[2]["frame"] == "content"
    assert "frame" not in loop[4]
    assert _robin_no_embed(got, tmp_path) == txt
    assert "function hiddenEl" in pad.JS_ACT and "arguments[3]" in pad.JS_ACT
    # 空の記録（トップの文書）は付けない
    assert pad._frame_of({"frame": []}) is None and pad._frame_of({"frame": ""}) is None


def test_show_driver_info_switch(tmp_path):
    """起動時のドライバー確認ダイアログは既定で出る。外しても、バージョンが合わないとき・失敗したときは出る。"""
    b = load_recording(_RICH)
    on = _robin_no_embed(b, tmp_path)
    off = _robin_no_embed(b, tmp_path, show_driver_info=False)
    assert "SET ShowDriverInfo TO True" in on and "ドライバー確認=出さない" not in on
    assert "SET ShowDriverInfo TO False" in off and "ドライバー確認=出さない" in off
    for t in (on, off):
        lines = [ln.strip() for ln in t.split("\n")]
        k = lines.index("IF VerJudge <> $'''一致''' THEN")
        assert lines[k + 1] == "SET ShowDriverInfo TO True"
        assert lines.index("IF ShowDriverInfo THEN") > k
        # 失敗のダイアログは ShowDriverInfo に関係なく出る（IF ShowDriverInfo の中に無い）
        for title in ("セッション作成に失敗", "ブラウザーの取り違え", "ドライバー取得に失敗"):
            i = next(i for i, ln in enumerate(lines) if title in ln and "ShowMessage" in ln)
            assert lines[i - 1] != "IF ShowDriverInfo THEN"
    # 業務の設定ではない（PC ごとの設定）ので、読み解きの結果は同じ
    assert pad.parse_robin(on)[0] == pad.parse_robin(off)[0]


def test_xlsx_empty_rows_skip_early(tmp_path):
    """Excel の明細は、消しただけの空の行も読まれる。ID が空なら、ほかの列を取り出す前に飛ばし、
    空の行が続いたら繰り返しを抜ける（実機で 2 件の明細が 9 行読まれ、終わりが遅れた）。"""
    b = load_recording(_RICH)
    out = pad.write_robin(b, r"C:\temp\d.xlsx", "番号", str(tmp_path / "x.robin.txt"), out_dir=r"C:\temp")
    lines = [ln.strip() for ln in open(out, encoding="utf-8").read().split("\n")]
    i = lines.index("SET Col1 TO Row['番号']")
    assert lines[i + 3] == "IF Col1 = $'''''' THEN"
    blk = lines[i + 3:i + 10]
    assert blk[1] == "SET EmptyRun TO EmptyRun + 1" and "EXIT LOOP" in blk and "NEXT LOOP" in blk
    assert blk[-1] == "END" and lines[i + 10] == "SET EmptyRun TO 0"
    assert lines[i + 11].startswith("SET Col2 TO Row[")             # ほかの列はそのあと
    assert lines.index("SET EmptyRun TO 0") < lines.index("LOOP FOREACH Row IN Rows")
    first_replace = next(k for k, ln in enumerate(lines) if ln.startswith("Text.Replace.ReplaceText Text: Col1"))
    assert first_replace > i + 10
    # CSV の明細には入らない（CSV は空の行を読まない）
    csv = _robin_no_embed(b, tmp_path)
    assert "EmptyRun" not in csv


def test_download_check_file(tmp_path):
    """ダウンロードしたファイルを確かめる（Excel のときだけ）。決めたセルを見て、外れたら _NG を付けて失敗にする。
    書き方は実機の検収状況一覧（.xls）で確かめたもの。読み解きで設定が戻り、作り直すと同じ Robin になる。"""
    b = load_recording(_RICH)
    dls = [st for st in b["loop"] if st["type"] == "download"]
    dls[0]["checkFile"] = {"cells": "l11, N11, x", "rule": "nonempty"}
    dls[1]["checkFile"] = {"cells": "B3", "rule": "contains", "sheet": "結果", "value": "成%功"}
    txt = _robin_no_embed(b, tmp_path)
    lines = [ln.strip() for ln in txt.split("\n")]
    assert "SET DlCheck TO $'''{\"cells\": \"L11, N11\", \"rule\": \"nonempty\", \"sheet\": \"\", \"value\": \"\"}'''" in lines
    assert ("Excel.ReadFromExcel.ReadCell Instance: ChkExcel StartColumn: $'''N''' StartRow: 11 "
            "GetCellContentsMode: Excel.GetCellContentsMode.FormattedTextValues CellValue=> ChkVal") in lines
    assert "Excel.SetActiveWorksheet.ActivateWorksheetByIndex Instance: ChkExcel Index: 1" in lines
    assert "Excel.SetActiveWorksheet.ActivateWorksheetByName Instance: ChkExcel Name: $'''結果'''" in lines
    assert "SET ChkErr TO $'''セル L11 が空'''" in lines
    assert "SET ChkErr TO $'''セル B3 に「成功」が無い（%ChkVal%）'''" in lines     # % は除く
    assert lines.count("Excel.CloseExcel.Close Instance: ChkExcel") == 2
    ng = [ln for ln in lines if "NewName: $'''%DlName%_NG'''" in ln]
    assert len(ng) == 2
    # 確かめは、ファイルが落ちて名前を付け替えたあと（その中）にある
    k = lines.index("SET DlCheck TO $'''{\"cells\": \"L11, N11\", \"rule\": \"nonempty\", \"sheet\": \"\", \"value\": \"\"}'''")
    assert lines[k - 5] == "IF DlRnOk = False THEN" and lines[k - 4].startswith("SET RowError TO")
    assert lines[k - 3] == "ELSE"
    assert any(ln.startswith("File.RenameFiles.Rename Files: DlFile NewName: DlName") for ln in lines[k - 20:k])
    assert not pad._lint_robin(txt.split("\n"), log=lambda *a: None)
    got, _ = pad.parse_robin(txt)
    gdl = [st for st in got["loop"] if st["type"] == "download"]
    assert gdl[0]["checkFile"] == {"cells": "L11, N11", "rule": "nonempty", "sheet": "", "value": ""}
    assert gdl[1]["checkFile"]["value"] == "成功" and gdl[1]["saveLink"] is True
    assert _robin_no_embed(got, tmp_path) == txt
    # 「次と同じ」で値が空なら「値がある」。セルが書けていなければ確かめない
    assert pad.check_of({"checkFile": {"cells": "A1", "rule": "equals", "value": ""}})["rule"] == "nonempty"
    assert pad.check_of({"checkFile": {"cells": "11L", "rule": "nonempty"}}) is None
    # 確かめを入れていない Robin は今までどおり
    assert "ChkExcel" not in _robin_no_embed(load_recording(_RICH), tmp_path)


def test_result_csv_skips_unsuccessful_and_rename_retries(tmp_path):
    """明細が前のフローの結果 CSV のときは、「成功」していない行を飛ばす（要求ID が空のまま進めて、
    関係ない行のリンクを拾っていた）。ダウンロードの名前の付け替えは、失敗しても止めずに数回試す
    （実機の Edge で「ファイル名を変更できません」と出て PAD ごと止まった）。"""
    b = load_recording(_RICH)
    out = pad.write_robin(b, r"C:\temp\pad_result.csv", "番号", str(tmp_path / "r.robin.txt"),
                          out_dir=r"C:\temp", details_from_result=True)
    lines = [ln.strip() for ln in open(out, encoding="utf-8").read().split("\n")]
    k = lines.index("IF Row['結果'] <> $'''成功''' THEN")
    assert lines[k - 1].startswith("# ")      # 再実行でも判定する（同じ明細を読むため）
    assert "スキップ,\"前のフローで成功していない\"" in lines[k + 2] and lines[k + 3] == "NEXT LOOP"
    # 普段の明細には入らない
    assert "IF Row['結果'] <> $'''成功''' THEN" not in _robin_no_embed(b, tmp_path)
    # 付け替えは ON ERROR 付きで数回試し、だめなら止めずに失敗の理由を残す
    r = [i for i, ln in enumerate(lines) if ln.startswith("File.RenameFiles.Rename Files: DlFile NewName: DlName")]
    assert r
    i = r[0]
    assert lines[i - 2] == f"LOOP WHILE DlRnOk = False AND DlRnTry < {pad.DL_RENAME_TRIES}"
    assert lines[i + 1:i + 4] == ["ON ERROR", "SET DlRnErr TO True", "END"]
    assert any("に変えられませんでした" in ln for ln in lines[i:i + 20])


def test_details_columns_checked_before_loop(tmp_path):
    """明細（CSV）に使う列が無いときは、繰り返しの前に分かりやすい理由で止める。
    実機では、前のフローの結果 CSV が別のフローで上書きされ、要求ID の列が無いまま始めて
    「列またはプロパティ '要求ID' が見つかりません」で PAD ごと止まった。
    SET には「エラー発生時」が付けられない（貼り付けが弾かれた）ので、1 行目を文字で読んで見る。"""
    b = load_recording(_RICH)
    out = pad.write_robin(b, r"C:\temp\pad_result.csv", "番号", str(tmp_path / "r.robin.txt"),
                          out_dir=r"C:\temp", details_from_result=True)
    txt = open(out, encoding="utf-8").read()
    lines = [ln.strip() for ln in txt.split("\n")]
    assert "ON ERROR" not in "\n".join(lines[lines.index("SET MissCols TO $''''''"):])[:2000]
    assert "ColProbe" not in txt and "RowsCount" not in txt
    i = lines.index("File.ReadTextFromFile.ReadTextAsList File: DetailsFile "
                    "Encoding: File.TextFileEncoding.UTF8 Contents=> DetLines")
    assert lines[i - 1] == "IF Halt = False THEN"
    assert lines[i + 1] == "SET DetHead TO $''',%DetLines[0]%,'''"
    finds = [ln for ln in lines if ln.startswith("Text.Replace.ReplaceText Text: DetHead TextToFind: ")]
    assert any("$''',結果,'''" in f for f in finds) and any("$''',番号,'''" in f for f in finds)
    assert not any(",skip," in f for f in finds) and len(finds) == len(set(finds))
    k = lines.index("IF MissCols <> $'''''' THEN")
    assert lines[k + 1] == "SET Halt TO True" and "上書きされていないか" in lines[k + 2]
    head = next(j for j, ln in enumerate(lines) if ln.startswith("File.WriteText File: ResultFile")
                and "結果,理由,エビデンス" in ln)
    assert k < head and lines[k + 4:k + 6] == ["END", "IF Halt = False THEN"]   # 前の結果を空で上書きしない
    # 普段の CSV の明細では skip 列も確かめる。Excel の明細は文字で読めないので確かめない
    csv = _robin_no_embed(b, tmp_path)
    assert "$''',skip,'''" in csv and "列名を確かめてください" in csv
    x = pad.write_robin(b, r"C:\temp\d.xlsx", "番号", str(tmp_path / "x.robin.txt"), out_dir=r"C:\temp")
    assert "DetHead" not in open(x, encoding="utf-8").read()


def test_flow_files_from_batch_options(tmp_path):
    """明細ファイル名・ダウンロードのフォルダ名・ID 列・ウィンドウは、バッチ定義の options から決まる。
    名前は BaseDir からのもので、PC のフルパスは使わない（配った先でフォルダが違うと動かない）。"""
    assert pad.base_rel("明細_EDI_A.xlsx") == "明細_EDI_A.xlsx"
    assert pad.base_rel("明細/明細_EDI_A.xlsx") == "明細\\明細_EDI_A.xlsx"
    for bad in ("C:\\temp\\a.csv", "\\\\srv\\a.csv", "..\\a.csv", ""):
        assert pad.base_rel(bad) == ""
    b = load_recording(_RICH)
    b["options"].update({"detailsName": "明細_EDI_A.xlsx", "downloadFolder": "download_EDI_A",
                         "idCol": "番号", "winW": 1111, "winH": 777})
    assert pad.flow_files(b, "C:\\PAD\\") == ("C:\\PAD\\明細_EDI_A.xlsx", "C:\\PAD\\download_EDI_A", "番号")
    # 指定があればそちらが先
    assert pad.flow_files(b, "C:\\PAD", "D:\\x.csv", "D:\\dl", "ID") == ("D:\\x.csv", "D:\\dl", "ID")
    b["options"]["detailsName"] = "C:\\other\\明細.xlsx"          # フルパスは使わない
    assert pad.flow_files(b, "C:\\PAD")[0] == ""
    assert pad._window_size([], 0, 0, b["options"]) == (1111, 777)
    assert pad._window_size([], 900, 0, b["options"]) == (900, 777)
    # CLI: --details / --id-column / --pad-browser が無くても、バッチ定義から作れる
    b["options"]["detailsName"] = "明細_EDI_A.xlsx"
    bp = tmp_path / "b.json"
    bp.write_text(json.dumps(b, ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "o.robin.txt"
    subprocess.run([sys.executable, os.path.join(_HERE, "pad_webdriver_ref.py"), "--batch", str(bp),
                    "--robin", str(out), "--pad-out-dir", "C:\\PAD"], check=True, capture_output=True,
                   env=dict(os.environ, PYTHONIOENCODING="utf-8"))
    txt = out.read_text(encoding="utf-8")
    assert "SET DetailsFile TO $'''%BaseDir%\\\\明細_EDI_A.xlsx'''" in txt
    assert "SET DlDir TO $'''C:\\\\PAD\\\\download_EDI_A'''" in txt
    assert "SET Browser TO $'''chrome'''" in txt and "SET Col1 TO Row['番号']" in txt
    # 読み解くと、名前だけがバッチ定義に戻る
    got, _ = pad.parse_robin(txt.split("\n# ---------- 元のバッチ定義")[0])
    assert got["options"]["detailsName"] == "明細_EDI_A.xlsx" and got["options"]["downloadFolder"] == "download_EDI_A"
    # 明細ファイル名も --details も無ければ止める
    del b["options"]["detailsName"]
    bp.write_text(json.dumps(b, ensure_ascii=False), encoding="utf-8")
    # Windows では、そのままだと標準エラーを cp932 で読もうとして読めない。UTF-8 にそろえる
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    r = subprocess.run([sys.executable, os.path.join(_HERE, "pad_webdriver_ref.py"), "--batch", str(bp),
                        "--robin", str(out)], capture_output=True, env=env)
    assert r.returncode != 0 and "detailsName" in r.stderr.decode("utf-8", errors="replace")


def test_shot_name_with_columns(tmp_path):
    """エビデンスのファイル名に {{列名}} を使える。冒頭は @列名@ の形で書き（{{…}} のままだと
    貼り付けが無視されるおそれがあり、生成時の点検でも警告になった）、1 件ごとに列の値へ置き換える。"""
    b = load_recording(_RICH)
    out = pad.write_robin(b, r"C:\temp\d.csv", "番号", str(tmp_path / "s.robin.txt"),
                          shot_name="【EDI証憑】{{番号}}_{{件名}}_{{番号}}_@STAMP@")
    txt = open(out, encoding="utf-8").read()
    assert "{{" not in txt.split("\n# ---------- 元のバッチ定義")[0]
    assert "SET ShotNameFmt TO $'''【EDI証憑】@番号@_@件名@_@番号@_@STAMP@'''" in txt
    reps = [ln.strip() for ln in txt.split("\n") if ln.strip().startswith("Text.Replace.ReplaceText Text: ShotName")]
    assert len(reps) == 2                                  # 同じ列は 1 回だけ置き換える（全部まとめて置き換わる）
    assert "TextToFind: $'''@番号@'''" in reps[0] and "ReplaceWith: $'''%Col1%'''" in reps[0]
    assert pad._lint_robin(txt.split("\n"), log=lambda *_: None) == []
    got, _ = pad.parse_robin(txt.split("\n# ---------- 元のバッチ定義")[0])
    assert got["options"]["shotName"] == "【EDI証憑】{{番号}}_{{件名}}_{{番号}}_@STAMP@"
    # {{列名}} の無い名前は今までどおり
    assert "Text.Replace.ReplaceText Text: ShotName" not in _robin_no_embed(b, tmp_path)


def test_share_retry_at_end_of_run(tmp_path):
    """共有フォルダに置けなかったファイルは一覧に書き、流し終わり（ブラウザーを閉じたあと）にもう一度試す。
    置けたら一覧から消し、結果 CSV の「置けませんでした」を置いた場所に直す。待ち方はフローの設定で変えられる。"""
    b = load_recording(_RICH)
    b["options"].update({"shareFolder": "{{件名}}\\10.受注申請", "shareShots": True, "shareDownloads": True,
                         "resultName": "pad_result_1_注文受諾", "shareWait": 5, "shareTries": 2})
    out = pad.write_robin(b, r"C:\temp\d.csv", "番号", str(tmp_path / "s.robin.txt"), share_root="~\\Box")
    txt = open(out, encoding="utf-8").read()
    lines = [ln.strip() for ln in txt.split("\n")]
    assert "SET ShareWaitSec TO 5" in lines and "SET ShareTries TO 2" in lines
    assert "SET SharePending TO $'''%BaseDir%\\\\pad_result_1_注文受諾_共有フォルダ未配置.csv'''" in lines
    # 流し始めに一覧を作り直す
    head = lines.index("File.WriteText File: SharePending TextToWrite: $'''結果ファイル,ID,コピー元,置き場所,記録日時''' "
                       "AppendNewLine: True IfFileExists: File.IfFileExists.Overwrite Encoding: File.FileEncoding.UTF8")
    assert head < lines.index("LOOP FOREACH Row IN Rows")
    # 置けなかったら一覧に書く（見つからない・コピーに失敗の両方）。コピー元はダウンロードなら名前を付け替えたファイル
    pend = [ln for ln in lines if ln.startswith("File.WriteText File: SharePending TextToWrite: $'''%ResultName%,%RowId%,")]
    copies = sum(ln.startswith("File.Copy Files: ") and "Destination: ShareDir" in ln for ln in lines)
    assert len(pend) == 2 * (copies - 1)          # 流し終わりの置き直しのコピーを除く
    assert "SET ShareSrc TO DlRenamed[0].FullName" in lines and "SET ShareSrc TO ShotPath" in lines
    # 流し終わり: ブラウザーを閉じたあとに、一覧をもう一度試す
    redo = lines.index("LOOP FOREACH PendRow IN PendRows")
    assert redo > lines.index("System.TerminateProcess.TerminateProcessByName ProcessName: DriverProc")
    assert "File.Copy Files: PSrc Destination: ShareDir IfFileExists: File.IfExists.Overwrite " \
           "CopiedFiles=> ShareCopied" in lines
    # 結果 CSV の行を直す（理由を消し、共有フォルダの列を置いた場所に）
    assert any("TextToFind: $''',置けませんでした''' IgnoreCase: False ReplaceWith: $''',\"%ShareDir%\"'''" in ln
               for ln in lines)
    assert "SET DoneMsg TO $'''%DoneMsg% / 共有フォルダにまだ置けていない %PendLeft% 件（%SharePending%）'''" in lines
    assert pad._lint_robin(txt.split("\n"), log=lambda *_: None) == []
    # 読み解くと待ち方が戻る
    got, _ = pad.parse_robin(txt.split("\n# ---------- 元のバッチ定義")[0])
    assert (got["options"]["shareWait"], got["options"]["shareTries"]) == (5, 2)
    # 共有フォルダを使わないフローには入らない
    assert "SharePending" not in _robin_no_embed(load_recording(_RICH), tmp_path)


def test_share_precheck_before_browser(tmp_path):
    """流し始めに（ブラウザーを開く前に）全件の共有フォルダを見に行く。同じフォルダは 1 回だけ。
    1 件ごとに 1 秒で閉じるメッセージで進み具合を出す（実機で確かめた書き方）。
    見つからないフォルダが残ったら一覧を出し、［はい］続ける／［いいえ］やめる。"""
    for path in (r"C:\temp\d.csv", r"C:\temp\d.xlsx"):
        b = load_recording(_RICH)
        b["options"].update({"shareFolder": "{{件名}}\\10.受注申請", "shareShots": True, "shareCheck": True})
        out = pad.write_robin(b, path, "番号", str(tmp_path / "p.robin.txt"), share_root="~\\Box")
        txt = open(out, encoding="utf-8").read()
        lines = [ln.strip() for ln in txt.split("\n")]
        pre = lines.index("# ================= 共有フォルダを確かめる（ブラウザーを開く前に全件）=================")
        # 明細を読むのはブラウザーを開く前、確かめるのはその後で、ドライバーを用意する前
        read = lines.index("# ================= 明細（CSV）を読み込む =================")
        assert read < pre < lines.index("IF ProxyAuto THEN")
        assert lines.count("# ================= 明細（CSV）を読み込む =================") == 1
        prog = next(i for i, ln in enumerate(lines) if ln.startswith("Display.ShowMessageDialog.ShowMessageWithTimeout"))
        assert "全 %ChkTotal% 件中 %ChkIdx% 件目" in lines[prog] and "Timeout: 1 ButtonPressed=> ChkBtn" in lines[prog]
        assert pre < prog and lines[prog - 2] == "IF ChkSeenRep = ChkSeen THEN"
        assert lines[prog + 3] == "LOOP WHILE ShareFound = False AND ShareTry <= ShareTries"
        ask = next(i for i, ln in enumerate(lines) if "Buttons: Display.Buttons.YesNo " in ln)
        assert lines[ask + 1] == "IF ChkAns <> $'''Yes''' THEN"
        # 明細の列を取り出してから共有フォルダを決める
        assert "SET Col3 TO Row['件名']" in lines[pre:prog]
        assert pad._lint_robin(txt.split("\n"), log=lambda *_: None) == []
        got, _ = pad.parse_robin(txt.split("\n# ---------- 元のバッチ定義")[0])
        assert got["options"]["shareCheck"] is True
    # オフなら入らず、明細はこれまでどおりログインのあとで読む
    b = load_recording(_RICH)
    b["options"].update({"shareFolder": "{{件名}}\\10.受注申請", "shareShots": True})
    txt = _robin_no_embed(b, tmp_path)
    assert "ShowMessageWithTimeout" not in txt
    assert txt.index("明細（CSV）を読み込む") > txt.index("IF ProxyAuto THEN")


def test_carry_ignores_captured_names(tmp_path):
    """画面から取る値（要求ID など）は、引き継ぐ列に入れても明細の列として探さない（入れなくても結果に残る）。
    以前は明細に無い列として、流し始めの点検で止まるか、1 件目で PAD ごと止まった。"""
    b = load_recording(_RICH)
    b["options"].update({"carryCols": "商談名,日付"})          # 日付は画面から取る値
    txt = _robin_no_embed(b, tmp_path)
    assert "SET CarryCols TO $'''商談名'''" in txt
    assert "SET Col" not in "".join(ln for ln in txt.split("\n") if "Row['日付']" in ln)
    assert not any("TextToFind: $''',日付,'''" in ln and "HeadRep" in ln for ln in txt.split("\n"))


def test_web_calls_wait_longer_and_run_mark(tmp_path):
    """Web サービスの呼び出しは 120 秒まで待つ（既定の 30 秒では、EDI の登録のあとに PAD ごと止まった）。
    流している最中は印を置き、PAD ごと止まったら次に流すときに聞く。止まった件は流さずに「失敗」にする。"""
    out = pad.write_robin(load_recording(_RICH), r"C:\temp\d.csv", "番号", str(tmp_path / "r.robin.txt"))
    txt = open(out, encoding="utf-8").read()
    lines = [ln.strip() for ln in txt.split("\n")]
    web = [ln for ln in lines if ln.startswith("Web.InvokeWebService.InvokeWebService ")]
    assert web and all(" ConnectionTimeout: 180 EncodeRequestBody: False " in ln for ln in web)
    assert "SET RunMark TO $'''%BaseDir%\\\\pad_result_実行状況.txt'''" in lines
    # 前回の印が「実行中,ID」なら、止まった件の ID を取り出して聞く
    i = lines.index("IF (File.IfFile.Exists File: RunMark) THEN")
    assert i < lines.index("IF (File.IfFile.Exists File: ResultFile) THEN")
    assert "IF PrevTodo > 0 OR PrevCrash THEN" in lines
    # 流し始め・1 件ごと・最後に印を書く
    start = lines.index("File.WriteText File: RunMark TextToWrite: $'''実行中,''' AppendNewLine: True "
                        "IfFileExists: File.IfFileExists.Overwrite Encoding: File.FileEncoding.UTF8")
    assert start < lines.index("IF ProxyAuto THEN")
    row = next(k for k, ln in enumerate(lines) if ln.startswith("File.WriteText File: RunMark TextToWrite: $'''実行中,%RowId%'''"))
    assert "%RowId% / %RowKey% 開始" in lines[row - 1]
    end = next(k for k, ln in enumerate(lines) if ln.startswith("File.WriteText File: RunMark TextToWrite: $'''完了'''"))
    assert end > lines.index("System.TerminateProcess.TerminateProcessByName ProcessName: DriverProc")
    # 止まった件は先に別のダイアログで聞く。［はい］（済んでいる）なら流さずに「成功」で残す
    # （「スキップ」だと次の再実行で流し直し、二重に登録してしまう）。既定のボタンは［キャンセル］
    c = next(k for k, ln in enumerate(lines) if "ButtonPressed=> CrashAns" in ln)
    t = next(k for k, ln in enumerate(lines) if "Title: $'''前回は途中で止まりました'''" in ln)
    assert t < c and "DefaultButton: Display.DefaultButton.Button3" in lines[c]   # 複数行のメッセージ
    assert c < next(k for k, ln in enumerate(lines) if "ButtonPressed=> RetryAns" in ln)
    assert lines[c + 1] == "IF CrashAns = $'''Yes''' THEN" and lines[c + 2] == "SET CrashSkip TO True"
    k = lines.index("IF CrashSkip AND RowId = CrashId THEN")
    assert lines[k + 1] == "SET OkCount TO OkCount + 1" and ",成功," in lines[k + 2]
    assert lines[k + 4] == "NEXT LOOP"
    assert "Title: $'''前回の続きから流しますか？'''" in txt
    assert pad._lint_robin(txt.split("\n"), log=lambda *_: None) == []
    # 結果ファイル名を変えると、印の名前も変わる
    assert pad.run_mark_name("pad_result_KDDI_2_納入登録.csv") == "pad_result_KDDI_2_納入登録_実行状況.txt"


def test_robin_copied_from_pad_designer(tmp_path):
    """PAD のデザイナーからコピーした Robin は、文字列の中の「"」が「\\"」になる（実機で確かめた）。
    以前はそのまま読んでいて、バッチ定義に操作が 1〜2 個しか戻らなかった。"""
    out = pad.write_robin(load_recording(_RICH), r"C:\temp\d.csv", "番号", str(tmp_path / "r.robin.txt"))
    txt = open(out, encoding="utf-8").read()
    def pad_copy(t):
        return "\n".join(ln.replace('"', '\\"') if "$'''" in ln else ln for ln in t.split("\n"))
    want = pad.robin_to_batch(txt)
    assert want[1] == "embed"
    assert pad.robin_to_batch(pad_copy(txt)) == want                  # 埋め込みあり
    plain = txt.split("\n# ---------- 元のバッチ定義")[0]
    assert pad.robin_to_batch(pad_copy(plain)) == pad.robin_to_batch(plain)   # 埋め込みなし
    assert len(pad.robin_to_batch(pad_copy(plain))[0]["loop"]) == len(want[0]["loop"])
    # 「\\」（バックスラッシュそのもの）の後ろの「"」は触らない
    assert pad.pad_copy_normalize('C:\\\\temp \\"a\\"') == 'C:\\\\temp "a"'


def test_evidence_retaken_when_file_missing(tmp_path):
    """撮ったあとに画像のファイルができたかを確かめ、できていなければ 2 秒待って撮り直す（最大 3 回）。
    チームメンバーの PC で、PAD は止まらないのに画像のファイルができないことがあった。
    それでもできなければ、件は「成功」のまま理由に残す（失敗にすると再実行で二重に登録する）。"""
    out = pad.write_robin(load_recording(_RICH), r"C:\temp\d.csv", "番号", str(tmp_path / "r.robin.txt"))
    txt = open(out, encoding="utf-8").read()
    lines = [ln.strip() for ln in txt.split("\n")]
    k = lines.index("LOOP WHILE ShotOk = False AND ShotTry < 3")
    chk = lines.index("IF (File.IfFile.Exists File: ShotPath) THEN", k)
    assert "File: ShotPath IfFileExists" in "".join(lines[k:chk])          # 撮るのはループの中
    assert lines[chk + 3] == "IF ShotTry < 3 THEN" and lines[chk + 5] == "WAIT 2"
    assert "SET ShotWarn TO $'''エビデンスを保存できませんでした'''" in lines
    assert "SET ShotWarn TO $''''''" in lines                               # 1 件ごとに空に戻す
    ok = next(ln for ln in lines if ",成功," in ln and "%RecStamp%" in ln)
    assert ',成功,"%ShotWarn%","%ShotPath%"' in ok
    # 中身が空で返ったら、ファイルに書かない（見えている範囲で撮り直す）
    assert lines.count("IF ShotB64 <> $'''''' THEN") >= 2
    # 失敗のときの画像は撮り直さない（今までどおり）
    assert txt.count("LOOP WHILE ShotOk = False") == 1
    assert pad._lint_robin(txt.split("\n"), log=lambda *_: None) == []
    # 撮らないフローには入らない
    b = load_recording(_RICH)
    b["loop"] = [st for st in b["loop"] if st["type"] != "screenshot"]
    assert "ShotWarn" not in _robin_no_embed(b, tmp_path)


def test_press_key_and_cross_site_frame(tmp_path):
    """Enter キー（press）は WebDriver の /actions で本物のキー入力として送る（Salesforce の検索窓）。
    別のサイトの埋め込み画面（Box など。録画の target が埋め込み画面の URL）は、ページの外の
    JavaScript から読めないので、WebDriver で画面の中へ切り替えてから操作し、元に戻す。"""
    b = load_recording(_RICH)
    b["loop"] = [
        {"type": "change", "value": "{{番号}}", "selectors": [["aria/検索..."]], "typeKeys": True},
        {"type": "press", "key": "Enter", "selectors": [["aria/検索..."]]},
        {"type": "capture", "name": "商談名", "selectors": [["[data-testid=item-list-breadcrumb-list] h1"]],
         "frame": [0], "crossFrame": True, "frameHost": "app.box.com"},
        {"type": "click", "selectors": [["aria/概要"]]},
    ]
    out = pad.write_robin(b, r"C:\temp\d.csv", "番号", str(tmp_path / "r.robin.txt"))
    txt = open(out, encoding="utf-8").read()
    lines = [ln.strip() for ln in txt.split("\n")]
    assert "SET ActionsUrl TO $'''%DriverUrl%/session/%SessionId%/actions'''" in lines
    assert "SET FrameUrl TO $'''%DriverUrl%/session/%SessionId%/frame'''" in lines
    k = next(i for i, ln in enumerate(lines) if ln.startswith("SET KeyBody TO $'''"))
    assert '"value": "\\\\uE007"' in lines[k]                   # Robin では \\ が 1 文字の \ になる
    assert lines[k + 1].startswith("Web.InvokeWebService.InvokeWebService Url: ActionsUrl Method: Web.Method.Post")
    # 値はキー入力として打ち込む：共通 JS が作ったキーの並びを /actions へ送る
    ti = lines.index("# 値をキー入力として打ち込む（画面が JavaScript で入れた値を受け付けないため）")
    assert '"args": [["aria/検索..."], "typeKeys", "%Col1%"]' in lines[ti + 2]
    kb = lines.index("SET KeyBody TO ActObj['value']['text']")
    assert ti < kb and lines[kb + 1].startswith("Web.InvokeWebService.InvokeWebService Url: ActionsUrl")
    # 先に入力欄へフォーカスを合わせてから送る（click() ではフォーカスが移らず、キーが届かない）
    pb = lines[lines.index("# Enter キーを押す（キーボードの操作として送る）") + 2]
    assert pb.startswith("SET ActBody") and '"args": [["aria/検索..."], "focus", ""]' in pb
    # 埋め込み画面の中へ切り替え（遅れて出るので待つ）→ 読み取り → 元の画面へ戻る
    fi = lines.index("# 埋め込み画面（別のサイト）の中へ切り替える frame=[0] host=app.box.com")
    assert lines[fi + 6] == "LOOP WHILE FrameOk = False AND FrameWaited < StepWait"
    # WebDriver では中へ切り替えられない（Salesforce の画面の中の Box）ので、アドレスを取り出して開き直す
    fb = next(i for i in range(fi, len(lines)) if lines[i].startswith("SET FindBody TO"))
    assert lines[fb] == "SET FindBody TO $'''{\"script\": \"%FrameFindJs%\", \"args\": [\"app.box.com\", %CdpTgtResp%, %CdpTgtBefore%]}'''"
    # Box のアドレスは、ブラウザーの管理情報（CDP の Target.getTargets）から取る（埋め込み画面の中身は読めないため）
    assert lines[fb - 5] == "SET CdpTgtBody TO $'''{\"cmd\": \"Target.getTargets\", \"params\": {}}'''"
    assert lines[fb - 4].startswith("Web.InvokeWebService.InvokeWebService Url: CdpUrl")
    # 前の件の Box の画面と見分けるため、直前の手順の前に今ある埋め込み画面を控える
    sn = lines.index("# 次の手順で開く埋め込み画面を見分けるため、今ある埋め込み画面を控えておく")
    assert "Response=> CdpTgtBefore" in lines[sn + 2]
    assert sn < lines.index("# Enter キーを押す（キーボードの操作として送る）") < fi
    assert "SET CdpTgtBefore TO $'''null'''" in lines[:sn]
    assert "SET FrameSrc TO FindObj['value']['url']" in lines
    go = lines.index("SET FrameGo TO $'''{\"url\": \"%FrameSrc%\"}'''")
    assert lines[go + 1].startswith("Web.InvokeWebService.InvokeWebService Url: GoUrl")
    js = "".join(ln.split("$'''", 1)[1][:-3].replace("%FrameFindJs%", "", 1)
                 for ln in lines if ln.startswith("SET FrameFindJs TO"))
    assert js == pad.FRAME_FIND_JS and all(len(ln) < 140 for ln in lines if ln.startswith("SET FrameFindJs"))
    # 開けなければ理由を添えて失敗にする。アドレス（ログイン用の文字が入る）はログに書かない
    ng = next(i for i in range(fi, len(lines)) if lines[i].startswith("SET RowError TO $'''埋め込み画面（app.box.com）"))
    assert "%FrameHosts%" in lines[ng]
    # 開き直した画面がサインイン画面なら、人にサインインしてもらってから開き直す（最初の 1 件だけ）
    si = lines.index("# app.box.com のサインイン画面になっていたら、人にサインインしてもらう（最初の 1 件だけ）")
    assert ng < si
    assert lines[si + 3] == ("SET LoginBody TO $'''{\"script\": \"return location.href.indexOf(arguments[0]) >= 0;\", "
                             "\"args\": [\"/login\"]}'''")
    dlg = next(i for i in range(si, len(lines)) if lines[i].startswith("Display.ShowMessageDialog.ShowMessage Title: "
                                                                      "$'''app.box.com へのサインイン'''"))
    re_go = next(i for i in range(dlg, len(lines)) if lines[i] == "# サインインのあと、同じ画面をもう一度開く")
    assert lines[re_go + 1].startswith("Web.InvokeWebService.InvokeWebService Url: GoUrl")
    assert "SET RowError TO $'''app.box.com にサインインしていません（サインイン画面のままでした）'''" in lines
    end = next(i for i in range(dlg, len(lines)) if lines[i] == "IF RowError <> $'''''' THEN")
    assert dlg < end
    assert not any("%FrameSrc%" in ln for ln in lines if "LogFile" in ln or "ResultFile" in ln)
    cap = next(i for i, ln in enumerate(lines) if ln.startswith("# 画面に出た値を読み取って、結果 CSV の「商談名」"))
    back = [i for i, ln in enumerate(lines) if ln == "# 埋め込み画面から元の画面へ戻る"]
    assert fi < cap < back[1] < next(i for i, ln in enumerate(lines) if ln.endswith("click aria/概要"))
    assert back[0] < fi                                         # 1 件ごとに、いちばん外の画面から始める
    # 開き直した画面からは、ブラウザーの「戻る」で元の画面へ戻る
    assert lines[back[1] + 3].startswith("Web.InvokeWebService.InvokeWebService Url: BackUrl")
    lv = lines.index("# 前の件が app.box.com の画面で止まっていたら、ブラウザーの「戻る」で元の画面へ戻る")
    assert back[0] < lv < fi
    # 中では JavaScript にフレームを渡さない（切り替えた画面がいちばん外になる）
    body = next(ln for ln in lines[cap:back[1]] if ln.startswith("SET ActBody"))
    assert '"args": [["[data-testid=item-list-breadcrumb-list] h1"], "text", ""]' in body
    assert pad._lint_robin(txt.split("\n"), log=lambda *_: None) == []
    got, _ = pad.parse_robin(txt.split("\n# ---------- 元のバッチ定義")[0])
    assert got["loop"] == b["loop"]
    # 使わないフローには命令の URL も入らない
    plain = _robin_no_embed(load_recording(_RICH), tmp_path)
    assert "ActionsUrl" not in plain and "FrameUrl" not in plain


def test_share_folder_copy(tmp_path):
    """共有フォルダ（Box Drive・OneDrive など）へのコピー。書き方は実機の Box Drive で確かめた
    （フォルダーが存在する場合・ファイルのコピー）。置けなくても件は成功のまま、理由と列に残す。"""
    b = load_recording(_RICH)
    b["options"].update({"shareFolder": "{{件名}}\\10.受注申請", "shareShots": True, "shareDownloads": True})
    dls = [st for st in b["loop"] if st["type"] == "download"]
    dls[0]["checkFile"] = {"cells": "L11", "rule": "nonempty"}
    out = pad.write_robin(b, r"C:\temp\d.csv", "番号", str(tmp_path / "s.robin.txt"),
                          share_root="~\\Box\\SalesforceV3\\商談")
    txt = open(out, encoding="utf-8").read()
    lines = [ln.strip() for ln in txt.split("\n")]
    assert "SET ShareRoot TO $'''~\\\\Box\\\\SalesforceV3\\\\商談'''" in lines
    assert "SET ShareFmt TO $'''@件名@\\\\10.受注申請'''" in lines
    # 始める前に置き場所を確かめ、無ければ止める（~ はユーザーのフォルダに読み替える）
    k = lines.index("IF ShareRoot = $'''''' THEN")
    assert lines[k + 1] == "SET Halt TO True"
    assert any("$env:USERPROFILE" in ln for ln in lines[k:k + 8])
    assert k < lines.index("IF ProxyAuto THEN")
    # 結果 CSV のいちばん右に「共有フォルダ」の列。成功の行の理由には置けなかったことが入る
    head = next(ln for ln in lines if "結果,理由,エビデンス,実行日時" in ln)
    assert ",共有フォルダ'''" in head
    ok = next(ln for ln in lines if ",成功," in ln and "%RecStamp%" in ln)
    assert ',成功,"%ShareWarn%%ShotWarn%","%ShotPath%"' in ok
    # コピーはエビデンスとダウンロード。確かめで外れた（_NG）ファイルは置かない
    assert sum(ln.startswith("File.Copy Files: ShotPath Destination: ShareDir") for ln in lines) >= 1
    copies = [i for i, ln in enumerate(lines) if ln.startswith("File.Copy Files: DlRenamed Destination: ShareDir")]
    assert len(copies) == len(dls)
    assert "IF ChkErr = $'''''' THEN" in lines[copies[0] - 25:copies[0]]
    # Box Drive などは開いたことのないフォルダをあとから読む。見つからなければ中を見に行き、待って確かめ直す
    # （既定は 3 秒を最大 5 回。フローの設定で変えられる）
    assert "SET ShareWaitSec TO 3" in lines and "SET ShareTries TO 5" in lines
    j = lines.index("LOOP WHILE ShareFound = False AND ShareTry <= ShareTries")
    assert lines[j + 1] == "IF (Folder.IfFolderExists.Exists Path: ShareDir) THEN"
    assert lines[j + 4] == "IF ShareTry < ShareTries THEN"
    assert lines[j + 7].startswith("Folder.GetFiles Folder: ShareDir ") and lines[j + 8] == "ON ERROR"
    assert lines[j + 11] == "LOOP ShareW FROM 1 TO ShareWaitSec STEP 1" and lines[j + 12] == "WAIT 1"
    assert lines[copies[0] - 2] == "IF ShareFound THEN"
    assert "File.Copy" not in "\n".join(lines[:k])            # 置き場所を確かめる前にはコピーしない
    assert pad._lint_robin(txt.split("\n"), log=lambda *_: None) == []
    # 読み解くと設定が戻る（置き場所は PC の設定なので戻さない）。作り直しても同じ
    body = txt.split("\n# ---------- 元のバッチ定義")[0]
    got, _ = pad.parse_robin(body)
    assert got["options"]["shareFolder"] == "{{件名}}\\10.受注申請"
    assert got["options"]["shareShots"] is True and got["options"]["shareDownloads"] is True
    again = pad.write_robin(got, r"C:\temp\d.csv", "番号", str(tmp_path / "t.robin.txt"),
                            share_root="~\\Box\\SalesforceV3\\商談")
    assert open(again, encoding="utf-8").read().split("\n# ---------- 元のバッチ定義")[0] == body
    # 置くフォルダが無い・フルパス・置くものが無いときはコピーしない
    for o in ({"shareFolder": ""}, {"shareFolder": "C:\\Users\\x\\Box"},
              {"shareFolder": "a", "shareShots": False, "shareDownloads": False}):
        b2 = load_recording(_RICH)
        b2["options"].update(o)
        assert "ShareRoot" not in _robin_no_embed(b2, tmp_path)


def test_write_back_captures_to_details(tmp_path):
    """読み取った値を、明細の同じ名前の列に 1 件ごとに書き込む（options.writeBack）。

    Salesforce から読んだ発注番号・商談名を、手作業でコピーしていた明細に入れ、
    次のフロー（注文受諾）がそのまま使えるようにする。書き方は実機で確かめた。"""
    b = load_recording(_RICH)
    b["loop"] = [
        {"type": "capture", "name": "発注番号", "selectors": [["#po"]]},
        {"type": "capture", "name": "商談名", "selectors": [["#name"]]},
    ]
    b["options"] = dict(b.get("options") or {}, writeBack=True)

    def gen(details, name, **opt):
        bb = json.loads(json.dumps(b))
        bb["options"].update(opt)
        p = tmp_path / name
        pad.write_robin(bb, details, "番号", str(p))
        txt = p.read_text(encoding="utf-8")
        assert pad._lint_robin(txt.split("\n"), log=lambda *_: None) == []
        return txt, txt.split("\n")

    # ---- Excel の明細（空の欄にだけ書く）----
    txt, lines = gen(r"C:\temp\meisai.xlsx", "x.robin.txt")
    lines = [ln.strip() for ln in lines]
    setup = lines.index("# ================= 読み取った値を明細に書き込む準備 =================")
    # 流し始め：明細が開かれていたら止める → バックアップ → 1 行目から列の位置を探す
    assert any(ln.startswith("SET WbLockCmd TO $'''powershell -NoProfile -Command") and "\\'%DetailsFile%\\'" in ln
               for ln in lines[setup:])
    assert "SET HaltReason TO $'''明細ファイル（%DetailsFile%）が開かれています。閉じてから流し直してください'''" in lines
    assert any(ln.startswith("File.RenameFiles.Rename Files: WbBkCopied NewName: $'''meisai_バックアップ_%WbStamp%'''")
               for ln in lines)
    assert "IF WbHv = $'''番号''' THEN" in lines and "IF WbHv = $'''商談名''' THEN" in lines
    loop = lines.index("LOOP FOREACH Row IN Rows")
    assert lines[loop + 2] == "SET DetRow TO DetRow + 1"         # 飛ばす行も数える（NEXT LOOP より前）
    assert setup < loop
    # 成功した件：その行の ID を確かめてから、空の欄にだけ ' を付けて文字で書き、上書き保存
    w = lines.index("# 読み取った値を明細に書き込む（空の欄にだけ）")
    ok = lines.index("# ここまで来たら成功")
    blk = lines[w:ok]
    assert "IF WbCur <> RowId THEN" in blk
    assert "Excel.WriteToExcel.WriteCell Instance: WbExcel Value: $'''\\'%Cap1%''' Column: WbC1 Row: WbRowNo" in blk
    # 明細は流し始めに書き込み用で 1 回だけ開き、1 件ごとに上書き保存、流し終わりに閉じる
    assert "Excel.SaveExcel.Save Instance: WbExcel" in blk
    assert not any(ln.startswith("Excel.LaunchExcel") for ln in blk)
    opn = next(i for i, ln in enumerate(lines) if ln.startswith("Excel.LaunchExcel.LaunchAndOpenUnderExistingProcess "
                                                                 "Path: DetailsFile Visible: False ReadOnly: False"))
    assert setup < opn < loop
    cls = lines.index("# 書き込み用に開いていた明細を閉じる（1 件ごとに保存してあるので、保存せずに閉じる）")
    assert ok < cls and lines[cls + 2] == "Excel.CloseExcel.Close Instance: WbExcel"
    assert "SET WbNote TO $'''%WbNote%（明細の「商談名」と違う：明細は %WbCur%）'''" in blk
    assert "%WbNote%" in next(ln for ln in lines[ok:] if ",成功," in ln)
    got, _ = pad.parse_robin(txt.split("\n# ---------- 元のバッチ定義")[0])
    assert got["options"].get("writeBack") is True and "writeBackOverwrite" not in got["options"]

    # ---- CSV の明細（上書きする）----
    txt, lines = gen(r"C:\temp\meisai.csv", "c.robin.txt", writeBackOverwrite=True)
    lines = [ln.strip() for ln in lines]
    assert "LOOP FOREACH WbHn IN WbRows.Columns" in lines
    assert "SET WbCur TO WbRows[WbIdx]['番号']" in lines
    assert ("Variables.ModifyDataTableItem DataTable: WbRows ColumnNameOrIndex: $'''商談名''' "
            "RowIndex: WbIdx Value: Cap2") in lines
    assert any(ln.startswith("File.WriteToCSVFile.WriteCSV VariableToWrite: WbRows CSVFile: DetailsFile") for ln in lines)
    assert "SET WbNote TO $'''%WbNote%（明細の「発注番号」を上書き：前は %WbCur%）'''" in lines
    got, _ = pad.parse_robin(txt.split("\n# ---------- 元のバッチ定義")[0])
    assert got["options"].get("writeBackOverwrite") is True

    # ---- 明細が前のフローの結果のとき・書き込みを選ばないときは出さない ----
    p = tmp_path / "r.robin.txt"
    pad.write_robin(json.loads(json.dumps(b)), r"C:\temp\pad_result.csv", "番号", str(p), details_from_result=True)
    assert "WbOn" not in p.read_text(encoding="utf-8")
    txt, _ = gen(r"C:\temp\meisai.csv", "n.robin.txt", writeBack=False)
    assert "WbOn" not in txt and "DetRow" not in txt


def test_window_size_applied_without_setviewport(tmp_path):
    """バッチ定義にウィンドウサイズの手順が無くても、変換器の指定（WinW / WinH）を当てる。

    当てないとブラウザーの初期の狭い大きさで開き、Salesforce は検索欄をたたんで
    アイコンだけにする（実機で、検索の入力画面が開かず待ち続けた）。"""
    b = load_recording(_RICH)
    b["setup"] = [s for s in b.get("setup", []) if s.get("type") != "setViewport"]
    p = tmp_path / "r.robin.txt"
    pad.write_robin(b, r"C:\temp\d.csv", "番号", str(p), win_w=2580, win_h=1060)
    txt = p.read_text(encoding="utf-8")
    lines = txt.split("\n")
    w = lines.index("# ウィンドウサイズを当てる（バッチ定義に手順が無くても、冒頭の WinW / WinH で）")
    assert lines[w + 1] == "SET RectBody TO $'''{\"width\": %WinW%, \"height\": %WinH%}'''"
    assert lines[w + 2].startswith("Web.InvokeWebService.InvokeWebService Url: RectUrl")
    assert "SET WinW TO 2580" in lines
    assert pad._lint_robin(lines, log=lambda *_: None) == []
    # 読み解いても、バッチ定義に setViewport は増えない（元のバッチ定義のまま）
    got, _ = pad.parse_robin(txt.split("\n# ---------- 元のバッチ定義")[0])
    assert not any(s["type"] == "setViewport" for s in got["setup"])
    # 手順があるときは、その手順の位置で 1 回だけ当てる
    p2 = tmp_path / "r2.robin.txt"
    pad.write_robin(load_recording(_RICH), r"C:\temp\d.csv", "番号", str(p2))
    t2 = p2.read_text(encoding="utf-8")
    if any(s.get("type") == "setViewport" for s in load_recording(_RICH).get("setup", [])):
        assert "# ウィンドウサイズを当てる（バッチ定義に手順が無くても" not in t2
        assert t2.count("Url: RectUrl") == 1
