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

"""Power Automate Desktop（PAD）版バッチの**参照実装**。

PAD には Web 自動化用のブラウザ拡張機能が必要だが、**WebDriver は拡張とは無関係**で、
`msedgedriver.exe` 自体がローカルの HTTP サーバーとして動く。したがって
「HTTP リクエストを送れるツール」があれば拡張なしでブラウザを操作できる。
PAD の「Web サービスの呼び出し」がまさにそれに当たる。

このスクリプトは **PAD が送るのと同じ HTTP 呼び出しを、同じ順序で送る**ことだけを行う
（Selenium も Playwright も使わず、Python 標準ライブラリの urllib のみ）。自宅で本スクリプトを
練習サイトに対して流して成功を確認し、`--trace` で出力される「HTTP 呼び出しの実物」を
そのまま PAD のフローに書き写す、という使い方を想定している。

設計上の要点:
  * 要素の特定と操作は **`/execute/sync`（JavaScript 実行）に一本化**する。
    W3C 標準の「要素を検索して要素 ID を得る → その ID を操作する」方式は往復が増え、
    `element-6066-11e4-a52e-4f735466cecf` という長いキーの取り回しが PAD では煩雑なため。
    結果として PAD 側は**同じ形の HTTP 呼び出し 1 種類**を用意し、送る引数を変えるだけで済む。
  * セレクタは既存の録画 JSON の候補リストをそのまま使える（css / xpath/ / text/ / aria/ / pierce/）。
    候補は JS 側で順に試し、最初に見つかったものを操作する。

使い方（例）:
  # 1) 別ターミナルで WebDriver を起動しておく
  #    msedgedriver.exe --port=9515
  # 2) 練習サイトに対してバッチを流し、PAD 用の手順書を出力する
  python pad_webdriver_ref.py --batch recordings/edi2_practice_batch.json \
      --details data/edi2_practice_batch.csv --trace output/pad_trace.md
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import urllib.error
import zlib
import urllib.request
from datetime import datetime

# 変換器の版。ブラウザ版（tools/pad_converter.html）と必ず同じ値にすること。
# 生成物の先頭に「# 変換器：…」として出るので、持ち込まれた Robin を見たときに
# どちらで、どの版で作られたものかが分かる。tools/verify_parity.mjs は
# この行だけ比較から外している（種類が違うので必ず食い違うため）。
CONVERTER_VERSION = "1.0.0"
CONVERTER_KIND = "Python版"

from engine_common import mask_secrets, resolve_secrets
from recorder_import import fill_value, load_recording
from details_io import load_details

# ---------------------------------------------------------------------------
# 要素の特定と操作をまとめて行う JavaScript。
# 引数: arguments[0]=セレクタ候補の配列, arguments[1]=操作, arguments[2]=値,
#       arguments[3]=フレーム（録画の "frame"。番号の並び [1] か名前。無ければ全部のフレームを探す）
# 押す・入れる相手は、まず見える要素から探す。type=hidden の入力欄は決して相手にしない。
#   フレーム型の画面で、位置で決めた目印（form > input:nth-of-type(1)）が先に見た別のフレームの
#   隠れた入力欄に当たり、押せたことになって何も起きなかった（実 EDI1 の「検索」）。
# どの候補でも見える要素が無いときだけ、display:none などで隠れた要素も相手にする。
#   実 EDI2 の開きメニュー（div.textdivresp）は、ウィンドウの幅によって隠れている側の要素が
#   録画される。隠れていても押せば親のリンクに届いて開くので、全部断るとメニューが開かなくなった。
# 戻り値: {"ok": true/false, "used": 実際に一致したセレクタ}
# PAD へはこの文字列を 1 行にして貼り付ける（--trace の出力にそのまま含まれる）。
# ---------------------------------------------------------------------------
# aria/ は、名前で付いている印（aria-label / title / alt）を先に探し、
# 見つからないときだけ要素の文字で探す。文字の一致より確かなので、同じ言葉が
# ページの前のほうにあっても取り違えない。実 EDI では、ツリーの三角印
# （title=拡張）より前に検索欄の選択肢（<option>拡張</option>）があり、
# そちらを押していたためツリーが開かなかった。
#
# **この中に // のコメントは書けない。** 1 行に連結して渡すので、それ以降が
# すべてコメントになってしまう。
# action の fill は、入れたあとフォーカスを外す（BLUR）。ブラウザーのウィンドウが前面で
# 操作中でないと、focus() / blur() を呼んでもフォーカスの合図（focus / blur の出来事）が
# 出ないことがある。合図で書式を整える欄（年月の 202610 を 2026-10 にするなど）は、
# 合図が出ないと整わないまま送られて無効になる（実 EDI1 の年月で確認）。そこで、合図が
# 出なかったときだけ、こちらから focus / blur の合図を出す。出たときは何もしない。
# action の saveLink は「名前を付けてリンク先を保存」と同じく、押さずにリンク先を受け取る。
# 押すと認証エラー（FNDWRR の Authentication failed.）になる画面（Oracle の要求の結果など）向け。
# 要素のリンク（祖先か子孫の a[href]）を、画面の中から fetch で裏で取りに行き（ログイン状態の
# クッキー付き）、受け取った中身を pad_download.拡張子 として保存する。拡張子は
# Content-Disposition の名前から（日本語の名前は文字化けしても、拡張子は取れる）、無ければ種類から。
# 中身が認証エラーの文字だけなら保存しない（ダウンロードが来ないので、その件は失敗になる）。
# 実機（Edge・Oracle EBS）で、リンクの写しを押す取り方は認証エラー、fetch は Excel が取れた。
JS_ACT = r"""
var PREFER = true, BLUR = true;
var cands = arguments[0], action = arguments[1], value = arguments[2], frame = arguments[3];
var Q = String.fromCharCode(39), DQ = String.fromCharCode(34);
function lit(s) { if (s.indexOf(Q) < 0) { return Q + s + Q; } return DQ + s + DQ; }
function docsOf(root, out) {
  out.push(root);
  var fs;
  try { fs = root.querySelectorAll(`iframe, frame`); } catch (e) { return out; }
  for (var k = 0; k < fs.length; k++) {
    var d = null;
    try { d = fs[k].contentDocument; } catch (e) { d = null; }
    if (d && out.indexOf(d) < 0) { docsOf(d, out); }
  }
  return out;
}
function frameDoc() {
  if (!frame || (frame.length !== undefined && !frame.length)) { return null; }
  try {
    if (typeof frame === `string`) {
      var all = docsOf(document, []);
      for (var q = 0; q < all.length; q++) {
        var fe = all[q].querySelectorAll(`iframe, frame`);
        for (var r = 0; r < fe.length; r++) {
          if ((fe[r].name === frame || fe[r].id === frame) && fe[r].contentDocument) { return fe[r].contentDocument; }
        }
      }
      return null;
    }
    var w = window;
    for (var s = 0; s < frame.length; s++) { w = w.frames[frame[s]]; }
    return w.document;
  } catch (e) { return null; }
}
function allDocs() {
  var fd = frameDoc();
  if (fd) { return docsOf(fd, []); }
  try { return docsOf(document, []); } catch (e) { return [document]; }
}
var LOOSE = false;
function deadEl(el) {
  return String(el.tagName || ``).toLowerCase() === `input` && String(el.type || ``).toLowerCase() === `hidden`;
}
function hiddenEl(el) {
  if (deadEl(el)) { return true; }
  try {
    var v = el.ownerDocument.defaultView;
    for (var p = el; p && p.nodeType === 1; p = p.parentElement || (p.parentNode && p.parentNode.host) || null) {
      var cs = v.getComputedStyle(p);
      if (cs && (cs.display === `none` || cs.visibility === `hidden`)) { return true; }
    }
  } catch (e) { return false; }
  return false;
}
function qs(doc, sel) {
  try { return doc.querySelector(sel); } catch (e) { return null; }
}
function qsa(doc, sel) {
  try { return doc.querySelectorAll(sel); } catch (e) { return []; }
}
function splitDesc(sel) {
  var toks = [], cur = ``, depth = 0;
  for (var k = 0; k < sel.length; k++) {
    var ch = sel.charAt(k);
    if (ch === `[` || ch === `(`) { depth++; }
    if (ch === `]` || ch === `)`) { depth--; }
    if (ch === ` ` && depth === 0) { if (cur) { toks.push(cur); } cur = ``; continue; }
    cur += ch;
  }
  if (cur) { toks.push(cur); }
  var out = [];
  for (var t = 0; t < toks.length; t++) {
    var tk = toks[t], n = out.length;
    var glue = n && (tk === `>` || tk === `+` || tk === `~` || out[n - 1].slice(-1) === `>` ||
      out[n - 1].slice(-1) === `+` || out[n - 1].slice(-1) === `~` || tk.charAt(0) === `>`);
    if (glue) { out[n - 1] = out[n - 1] + ` ` + tk; } else { out.push(tk); }
  }
  return out;
}
function deepIn(root, sel, out, seen) {
  var hits = qsa(root, sel);
  for (var k = 0; k < hits.length; k++) { if (!seen.has(hits[k])) { seen.add(hits[k]); out.push(hits[k]); } }
  if (root.shadowRoot) { deepIn(root.shadowRoot, sel, out, seen); }
  var all = qsa(root, `*`);
  for (var m = 0; m < all.length; m++) { if (all[m].shadowRoot) { deepIn(all[m].shadowRoot, sel, out, seen); } }
  return out;
}
function deepQuery(doc, sel) {
  var parts = splitDesc(String(sel).trim());
  if (String(sel).indexOf(`,`) >= 0) { parts = [String(sel).trim()]; }
  var cur = [doc];
  for (var p = 0; p < parts.length && cur.length; p++) {
    var nxt = [], seen = new Set();
    for (var c = 0; c < cur.length; c++) { deepIn(cur[c], parts[p], nxt, seen); }
    cur = nxt;
  }
  return parts.length ? cur : [];
}
function shadowRoots(root, out) {
  var all = qsa(root, `*`);
  for (var m = 0; m < all.length; m++) {
    if (all[m].shadowRoot) { out.push(all[m].shadowRoot); shadowRoots(all[m].shadowRoot, out); }
  }
  return out;
}
function deepTextAll(doc, t) {
  var out = [], roots = shadowRoots(doc, []);
  for (var r2 = 0; r2 < roots.length; r2++) {
    var els = qsa(roots[r2], `*`);
    for (var e2 = 0; e2 < els.length; e2++) {
      var x = els[e2];
      if (String(x.tagName || ``).toLowerCase() === `script`) { continue; }
      var own = ``;
      for (var c2 = x.firstChild; c2; c2 = c2.nextSibling) { if (c2.nodeType === 3) { own += c2.nodeValue; } }
      if (own.trim() === t) { out.push(x); }
    }
  }
  return out;
}
function byXPath(doc, xp) {
  try { return doc.evaluate(xp, doc, null, 9, null).singleNodeValue; }
  catch (e) { return null; }
}
function byXPathAll(doc, xp) {
  var out = [];
  try {
    var r = doc.evaluate(xp, doc, null, 7, null);
    for (var k = 0; k < r.snapshotLength; k++) { out.push(r.snapshotItem(k)); }
  } catch (e) { return out; }
  return out;
}
function clickable(el) {
  var t = String(el.tagName || ``).toLowerCase();
  var role = String((el.getAttribute && el.getAttribute(`role`)) || ``);
  if (t === `a`) { return el.hasAttribute(`href`) || el.hasAttribute(`onclick`); }
  if (t === `button` || t === `select` || t === `textarea` || t === `label`) { return true; }
  if (t === `input`) { return String(el.type || ``).toLowerCase() !== `hidden`; }
  if (role === `button` || role === `link`) { return true; }
  return !!(el.hasAttribute && el.hasAttribute(`onclick`));
}
function shown(el) {
  try { return el.getClientRects().length > 0; } catch (e) { return true; }
}
function inClickable(el) {
  for (var p = el; p && p.nodeType === 1; p = p.parentElement) {
    if (clickable(p)) { return true; }
  }
  return false;
}
function pickEl(list) {
  if (!list || !list.length) { return null; }
  if (action === `click` || action === `fill` || action === `text`) {
    var vis = [];
    for (var h = 0; h < list.length; h++) { if (LOOSE ? !deadEl(list[h]) : !hiddenEl(list[h])) { vis.push(list[h]); } }
    if (!vis.length) { return null; }
    list = vis;
  }
  if (list.length === 1 || !PREFER || action !== `click`) { return list[0]; }
  if (inClickable(list[0])) { return list[0]; }
  for (var a = 0; a < list.length; a++) {
    if (clickable(list[a]) && shown(list[a])) { return list[a]; }
  }
  for (var b = 0; b < list.length; b++) {
    if (clickable(list[b])) { return list[b]; }
  }
  return list[0];
}
function findIn(doc, sel) {
  try {
    if (sel.indexOf(`id/`) === 0) { return pickEl(qsa(doc, `[id=` + lit(sel.slice(3)) + `]`)); }
    if (sel.indexOf(`xpath/`) === 0) { return pickEl(byXPathAll(doc, sel.slice(6))); }
    if (sel.indexOf(`text/`) === 0) {
      var t = sel.slice(5).trim();
      var tl = byXPathAll(doc, `//*[not(self::script) and normalize-space(text())=` + lit(t) + `]`);
      return pickEl(tl) || pickEl(deepTextAll(doc, t));
    }
    if (sel.indexOf(`aria/`) === 0) {
      var n = sel.slice(5).split(`[`)[0].trim();
      var el = qs(doc, `[aria-label=` + lit(n) + `]`)
            || qs(doc, `[title=` + lit(n) + `]`)
            || qs(doc, `[alt=` + lit(n) + `]`);
      if (el && !hiddenEl(el)) { return el; }
      el = byXPath(doc, `//*[not(self::script) and (@aria-label=` + lit(n)
                   + ` or @title=` + lit(n) + ` or @alt=` + lit(n) + `)]`);
      if (el && !hiddenEl(el)) { return el; }
      var al = qsa(doc, `[aria-label=` + lit(n) + `], [title=` + lit(n) + `], [alt=` + lit(n) + `]`);
      var ah = pickEl(al);
      if (ah) { return ah; }
      var at2 = pickEl(byXPathAll(doc, `//*[not(self::script) and normalize-space(text())=` + lit(n) + `]`));
      if (at2) { return at2; }
      var ad = pickEl(deepQuery(doc, `[aria-label=` + lit(n) + `], [title=` + lit(n) + `], [alt=` + lit(n) + `]`));
      if (ad) { return ad; }
      ad = pickEl(deepTextAll(doc, n));
      if (ad) { return ad; }
      return el || pickEl(al);
    }
    if (sel.indexOf(`row/`) === 0) {
      var key = sel.slice(4).trim();
      var scope = ``;
      var at = key.indexOf(`@@`);
      if (at >= 0) { scope = key.slice(at + 2).trim(); key = key.slice(0, at).trim(); }
      if (!key) { return null; }
      var heads = scope ? doc.querySelectorAll(`h1, h2, h3, h4, [role=heading]`) : [];
      var rows = doc.querySelectorAll(`tr`);
      for (var r = 0; r < rows.length; r++) {
        var txt = (rows[r].innerText || ``) + (rows[r].textContent || ``);
        if (txt.indexOf(key) < 0) { continue; }
        if (scope) {
          var near = null;
          for (var h = 0; h < heads.length; h++) {
            if (heads[h].compareDocumentPosition(rows[r]) & 4) { near = heads[h]; }
          }
          if (!near || (near.textContent || ``).indexOf(scope) < 0) { continue; }
        }
        var hit = rows[r].querySelector(`a[href], button, input[type=image]`);
        if (!hit) { hit = rows[r].querySelector(`a, img`); }
        if (hit) { return hit; }
      }
      return null;
    }
    if (sel.indexOf(`pierce/`) === 0) { return pickEl(deepQuery(doc, sel.slice(7))); }
    var plain = pickEl(qsa(doc, sel));
    if (plain) { return plain; }
    return pickEl(deepQuery(doc, sel));
  } catch (e) { return null; }
}
function find(sel) {
  var docs = allDocs();
  for (var j = 0; j < docs.length; j++) {
    var hit = findIn(docs[j], sel);
    if (hit && (action === `click` || action === `fill` || action === `text`) && (LOOSE ? deadEl(hit) : hiddenEl(hit))) { hit = null; }
    if (hit) { return hit; }
  }
  return null;
}
if (action === `scroll`) {
  var docs = allDocs();
  var moved = 0;
  for (var j = 0; j < docs.length; j++) {
    var all = docs[j].querySelectorAll(`div, table, tbody`);
    for (var k = 0; k < all.length; k++) {
      var el = all[k];
      if (el.scrollHeight > el.clientHeight + 10 && el.clientHeight > 40) {
        var before = el.scrollTop;
        el.scrollTop = before + el.clientHeight;
        if (el.scrollTop !== before) { moved = moved + 1; }
      }
    }
    if (docs[j].defaultView) { docs[j].defaultView.scrollBy(0, 400); }
  }
  return { ok: true, used: null, moved: moved };
}
if (action === `after` || action === `afterDigits`) {
  var docs = allDocs();
  var src = ``;
  for (var j = 0; j < docs.length; j++) {
    var b = docs[j].body || docs[j].documentElement;
    if (b) { src = src + (b.innerText || ``) + ` ` + (b.textContent || ``) + ` `; }
  }
  var at = value ? src.indexOf(value) : -1;
  if (at < 0) { return { ok: false, used: null }; }
  var rest = src.slice(at + value.length, at + value.length + 80);
  var out = ``;
  var p = 0;
  if (action === `afterDigits`) {
    var isNum = function (c) { return c >= `0` && c <= `9`; };
    while (p < rest.length && p < 10 && !isNum(rest.charAt(p))) { p = p + 1; }
    while (p < rest.length && isNum(rest.charAt(p))) {
      out = out + rest.charAt(p);
      p = p + 1;
    }
  } else {
    var skip = `:：=　`;
    var blank = function (c) { return c.charCodeAt(0) <= 32; };
    while (p < rest.length && (blank(rest.charAt(p)) || skip.indexOf(rest.charAt(p)) >= 0)) {
      p = p + 1;
    }
    var stop = `。、　`;
    while (p < rest.length && out.length < 50 && !blank(rest.charAt(p)) &&
           stop.indexOf(rest.charAt(p)) < 0) {
      out = out + rest.charAt(p);
      p = p + 1;
    }
  }
  if (!out) { return { ok: false, used: null }; }
  return { ok: true, used: null, text: out };
}
if (action === `idle`) {
  var why = ``;
  var arm = function (win) {
    if (!win || win.__padIdle) { return; }
    var st = win.setTimeout, ct = win.clearTimeout, pend = {}, box = { timers: pend, xhr: 0, nav: false };
    win.__padIdle = box;
    win.setTimeout = function (fn, ms) {
      var rest = Array.prototype.slice.call(arguments, 2);
      var delay = Number(ms) || 0;
      if (delay > 3000) { return st.apply(win, arguments); }
      var id = st.call(win, function () {
        delete pend[id];
        if (typeof fn === `function`) { return fn.apply(win, rest); }
        return win.eval(String(fn));
      }, delay);
      pend[id] = true;
      return id;
    };
    win.clearTimeout = function (id) { delete pend[id]; return ct.call(win, id); };
    try {
      var send = win.XMLHttpRequest.prototype.send;
      win.XMLHttpRequest.prototype.send = function () {
        box.xhr = box.xhr + 1;
        this.addEventListener(`loadend`, function () { box.xhr = Math.max(0, box.xhr - 1); });
        return send.apply(this, arguments);
      };
    } catch (e) {}
    try {
      if (win.fetch) {
        var f0 = win.fetch;
        win.fetch = function () {
          box.xhr = box.xhr + 1;
          var done = function () { box.xhr = Math.max(0, box.xhr - 1); };
          var pr = f0.apply(win, arguments);
          pr.then(done, done);
          return pr;
        };
      }
    } catch (e) {}
    try { win.addEventListener(`beforeunload`, function () { box.nav = true; }); } catch (e) {}
  };
  var idocs = allDocs();
  for (var j = 0; j < idocs.length; j++) {
    var dv = idocs[j].defaultView;
    if (idocs[j].readyState !== `complete`) { why = why + j + `:読込中 `; }
    arm(dv);
    var bx = dv && dv.__padIdle;
    if (bx) {
      var n = Object.keys(bx.timers).length;
      if (n) { why = why + j + `:予約` + n + ` `; }
      if (bx.xhr) { why = why + j + `:通信` + bx.xhr + ` `; }
      if (bx.nav) { why = why + j + `:移動中 `; }
    }
  }
  if (window.__padClickAt && Date.now() - window.__padClickAt < 700) { why = why + `押した直後 `; }
  return { ok: !why, used: null, text: why.trim() };
}
if (action === `exists`) {
  var docs = allDocs();
  var txt = ``;
  for (var j = 0; j < docs.length; j++) {
    var b = docs[j].body || docs[j].documentElement;
    if (b) { txt = txt + (b.innerText || ``) + (b.textContent || ``); }
  }
  return { ok: txt.indexOf(value) >= 0, used: null };
}
var passes = (action === `click` || action === `fill` || action === `focus` || action === `typeKeys`) ? 2 : 1;
function editable(x) {
  if (!x) { return false; }
  var tg = (x.tagName || ``).toLowerCase();
  return tg === `input` || tg === `textarea` || x.isContentEditable === true;
}
function deepActive() {
  var a = document.activeElement;
  while (a && a.shadowRoot && a.shadowRoot.activeElement) { a = a.shadowRoot.activeElement; }
  return a;
}
for (var n = 0; n < cands.length * passes; n++) {
  var i = n < cands.length ? n : n - cands.length;
  LOOSE = n >= cands.length;
  var el = find(cands[i]);
  if (!el) { continue; }
  if (action === `click`) {
    try { el.scrollIntoView({ block: `center` }); } catch (e) {}
    window.__padClickAt = Date.now();
    el.click();
  } else if (action === `typeKeys`) {
    if (!editable(el)) {
      var innerEl = el.querySelector ? el.querySelector(`input, textarea`) : null;
      var act0 = deepActive();
      el = innerEl || (editable(act0) ? act0 : el);
    }
    try { el.scrollIntoView({ block: `center` }); } catch (e) {}
    el.focus();
    try { if (el.select) { el.select(); } } catch (e) {}
    var ks = [];
    var chars = Array.from(String(value));
    for (var kc = 0; kc < chars.length; kc++) {
      ks.push({ type: `keyDown`, value: chars[kc] });
      ks.push({ type: `keyUp`, value: chars[kc] });
    }
    return { ok: true, used: cands[i], text: JSON.stringify({ actions: [{ type: `key`, id: `kb`, actions: ks }] }) };
  } else if (action === `focus`) {
    if (!editable(el)) {
      var innerF = el.querySelector ? el.querySelector(`input, textarea`) : null;
      var actF = deepActive();
      el = innerF || (editable(actF) ? actF : el);
    }
    try { el.scrollIntoView({ block: `center` }); } catch (e) {}
    var gotK = false;
    var onK = function () { gotK = true; };
    el.addEventListener(`focus`, onK);
    el.focus();
    if (!gotK) { try { el.dispatchEvent(new FocusEvent(`focus`)); } catch (e) {} }
    el.removeEventListener(`focus`, onK);
  } else if (action === `fill`) {
    var gotF = false, gotB = false;
    var onF = function () { gotF = true; };
    var onB = function () { gotB = true; };
    el.addEventListener(`focus`, onF);
    el.addEventListener(`blur`, onB);
    el.focus();
    if (!gotF) { try { el.dispatchEvent(new FocusEvent(`focus`)); } catch (e) {} }
    el.value = value;
    el.dispatchEvent(new Event(`input`, { bubbles: true }));
    el.dispatchEvent(new Event(`change`, { bubbles: true }));
    if (BLUR) {
      try { el.blur(); } catch (e) {}
      if (!gotB) { try { el.dispatchEvent(new FocusEvent(`blur`)); } catch (e) {} }
    }
    el.removeEventListener(`focus`, onF);
    el.removeEventListener(`blur`, onB);
  } else if (action === `saveLink`) {
    var a = el.closest ? el.closest(`a[href]`) : null;
    if (!a && el.querySelector) { a = el.querySelector(`a[href]`); }
    if (!a) { continue; }
    var d = el.ownerDocument || document;
    var w = d.defaultView || window;
    w.__padDlError = ``;
    w.fetch(a.href, { credentials: `include` }).then(function (r) {
      var ct = (r.headers.get(`content-type`) || ``).toLowerCase();
      var cd = r.headers.get(`content-disposition`) || ``;
      return r.blob().then(function (b) {
        var head = ct.indexOf(`text/`) === 0 && b.size < 2000 ? b.text() : Promise.resolve(``);
        return head.then(function (tx) {
          if (tx.indexOf(`Authentication failed`) >= 0) { w.__padDlError = tx.trim(); return; }
          var ext = ``;
          var k = cd.toLowerCase().indexOf(`filename`);
          if (k >= 0) {
            var nm = cd.slice(k);
            var p = nm.lastIndexOf(`.`);
            for (var j = p + 1; p >= 0 && j < nm.length; j++) {
              var ch = nm.charAt(j);
              if ((ch >= `a` && ch <= `z`) || (ch >= `A` && ch <= `Z`) || (ch >= `0` && ch <= `9`)) { ext += ch; } else { break; }
            }
          }
          if (!ext) {
            ext = ct.indexOf(`spreadsheetml`) >= 0 ? `xlsx` : ct.indexOf(`ms-excel`) >= 0 ? `xls` :
              ct.indexOf(`pdf`) >= 0 ? `pdf` : ct.indexOf(`csv`) >= 0 ? `csv` :
              ct.indexOf(`zip`) >= 0 ? `zip` : ct.indexOf(`html`) >= 0 ? `html` : `bin`;
          }
          var t = d.createElement(`a`);
          t.href = w.URL.createObjectURL(b);
          t.download = `pad_download.` + ext.toLowerCase();
          t.style.display = `none`;
          (d.body || d.documentElement).appendChild(t);
          t.click();
          t.remove();
          w.setTimeout(function () { w.URL.revokeObjectURL(t.href); }, 60000);
        });
      });
    }).catch(function (e) { w.__padDlError = String(e); });
  } else if (action === `text`) {
    var s = el.innerText || el.textContent || ``;
    return { ok: true, used: cands[i], text: s.trim() };
  }
  return { ok: true, used: cands[i] };
}
return { ok: false, used: null };
"""


JS_ACT_FLAGS = "var PREFER = true, BLUR = true;"


def js_act_oneline(prefer_clickable: bool = True, blur_after_fill: bool = True) -> str:
    """JS_ACT を 1 行にする（Robin の文字列リテラルや JSON へ安全に埋め込むため）。
    JS_ACT は二重引用符とバックスラッシュを含まない書き方に統一してあるので、
    JSON へ入れてもエスケープが発生せず、PAD 側でも壊れない。

    先頭行の PREFER / BLUR はサイトの設定。
      PREFER … クリックで目印に合う要素が複数あり、先頭の要素もその外側も
               押して動くものでないときだけ、押して動く要素を探す
               （Oracle は区画の div とリンクの a に同じ id を付けることがある）。
               先頭が押せるもの・リンクの中の画像などなら、今までどおり先頭を押す
      BLUR   … 入力のあとフォーカスを外す（外したときに確定するサイト向け）"""
    one = " ".join(line.strip() for line in JS_ACT.strip().splitlines() if line.strip())
    flags = (f"var PREFER = {'true' if prefer_clickable else 'false'}, "
             f"BLUR = {'true' if blur_after_fill else 'false'};")
    return one.replace(JS_ACT_FLAGS, flags, 1)


class WebDriverHTTP:
    """W3C WebDriver を HTTP で直接叩く最小クライアント（標準ライブラリのみ）。"""

    def __init__(self, base_url: str = "http://127.0.0.1:9515",
                 browser_name: str = "MicrosoftEdge", trace: list | None = None):
        self.base = base_url.rstrip("/")
        self.browser_name = browser_name
        self.session_id: str | None = None
        self.trace = trace if trace is not None else []

    # ---- 低レベル ---------------------------------------------------------
    def _call(self, method: str, path: str, body: dict | None = None,
              note: str = "", trace_body: dict | None = None):
        """trace_body を渡した場合は、記録にはそちら（秘密情報を含まない版）を残す。
        実際に送信するのは常に body。"""
        url = self.base + path
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Content-Type", "application/json; charset=utf-8")
        # PAD に書き写すための記録（秘密情報は解決前＝プレースホルダのまま残す）
        shown = trace_body if trace_body is not None else body
        if shown is not None:
            shown = json.loads(mask_secrets(json.dumps(shown, ensure_ascii=False)))
        self.trace.append({"method": method, "path": path, "body": shown, "note": note})
        try:
            # localhost へはプロキシを経由させない（PAD でも同じ配慮が要る）
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=60) as res:
                payload = json.loads(res.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")
            try:
                v = json.loads(detail).get("value", {})
                msg = f'{v.get("error", "")}: {v.get("message", "")[:200]}'
            except Exception:
                msg = detail[:200]
            raise RuntimeError(f"WebDriver エラー [{method} {path}] {msg}") from None
        except urllib.error.URLError as e:
            raise RuntimeError(
                f"WebDriver に接続できません（{self.base}）: {e.reason}. "
                "msedgedriver.exe が起動しているか、プロキシ除外設定を確認してください。"
            ) from None
        return payload.get("value")

    # ---- セッション -------------------------------------------------------
    def start(self) -> str:
        body = {"capabilities": {"alwaysMatch": {"browserName": self.browser_name}}}
        value = self._call("POST", "/session", body, note="セッション開始（ブラウザ起動）")
        self.session_id = (value or {}).get("sessionId")
        if not self.session_id:
            raise RuntimeError("セッション ID を取得できませんでした")
        return self.session_id

    def _s(self, tail: str) -> str:
        return f"/session/{self.session_id}{tail}"

    def quit(self) -> None:
        if self.session_id:
            try:
                self._call("DELETE", self._s(""), note="セッション終了（ブラウザを閉じる）")
            except Exception:
                pass
            self.session_id = None

    # ---- 操作 -------------------------------------------------------------
    def navigate(self, url: str) -> None:
        self._call("POST", self._s("/url"), {"url": url}, note=f"ページを開く: {url}")

    def set_window(self, width: int, height: int) -> None:
        self._call("POST", self._s("/window/rect"),
                   {"width": int(width), "height": int(height)},
                   note=f"ウィンドウサイズ {width}x{height}")

    def execute(self, script: str, args: list, note: str = "",
                trace_args: list | None = None):
        trace_body = None
        if trace_args is not None:
            trace_body = {"script": script, "args": trace_args}
        return self._call("POST", self._s("/execute/sync"),
                          {"script": script, "args": args},
                          note=note, trace_body=trace_body)

    def screenshot(self, path: str) -> str:
        """スクリーンショットを保存する。ファイル名末尾に _YYYYMMDD_HHMMSS を付ける。
        （PAD では base64 を扱う代わりに、PAD 標準の「スクリーンショットを取得」でもよい）"""
        b64 = self._call("GET", self._s("/screenshot"), note="スクリーンショット取得（base64）")
        root, ext = os.path.splitext(path)
        ext = ext or ".png"
        out = f"{root}_{datetime.now().strftime('%Y%m%d_%H%M%S')}{ext}"
        os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
        with open(out, "wb") as f:
            f.write(base64.b64decode(b64))
        return os.path.abspath(out)

    # ---- 高レベル（JS 一本化） -------------------------------------------
    def act(self, candidates: list, action: str, value: str = "", note: str = "") -> dict:
        resolved = resolve_secrets(value) if action == "fill" else value
        res = self.execute(JS_ACT, [list(candidates), action, resolved],
                           note=note,
                           trace_args=[list(candidates), action, value]) or {}
        if not res.get("ok"):
            raise RuntimeError(
                f"要素が見つからないか操作できません（action={action}, 候補={candidates}）")
        return res


# ---------------------------------------------------------------- ステップ実行
def _candidates(step: dict) -> list:
    """録画 JSON の selectors（[[sel], [sel], ...]）を平坦な候補リストにする。"""
    out = []
    for group in step.get("selectors", []):
        if isinstance(group, list):
            out.extend([s for s in group if isinstance(s, str)])
        elif isinstance(group, str):
            out.append(group)
    return out


def exec_step(drv: WebDriverHTTP, step: dict, values: dict, out_dir: str,
              log=print, tag: str = "") -> None:
    t = step.get("type")
    if t == "comment":
        log(f"  {tag}💬 {fill_value(step.get('text', ''), values)}")
        return
    if t == "setViewport":
        w, h = step.get("width"), step.get("height")
        if w and h:
            drv.set_window(w, h)
            log(f"  {tag}ウィンドウサイズ → {w}x{h}")
        return
    if t == "navigate":
        url = fill_value(step.get("url", ""), values)
        drv.navigate(url)
        log(f"  {tag}navigate {url}")
        return
    if t in ("click", "doubleClick"):
        cands = [fill_value(s, values) for s in _candidates(step)]
        res = drv.act(cands, "click", note=f"クリック {cands[:1]}")
        log(f"  {tag}クリック: {res.get('used')}")
        return
    if t == "change":
        cands = [fill_value(s, values) for s in _candidates(step)]
        val = fill_value(step.get("value", ""), values)
        res = drv.act(cands, "fill", val, note=f"入力 {cands[:1]}")
        log(f"  {tag}入力: {res.get('used')} ← 「{mask_secrets(val)}」")
        return
    if t == "screenshot":
        name = fill_value(step.get("name", "screenshot"), values)
        saved = drv.screenshot(os.path.join(out_dir, name + ".png"))
        log(f"  {tag}📸 {saved}")
        return
    if t == "assertText":                      # 完了メッセージの確認（任意）
        text = fill_value(step.get("text", ""), values)
        res = drv.act([], "exists", text, note=f"完了確認: {text}")
        log(f"  {tag}✔ 画面に「{text}」を確認")
        return
    log(f"  {tag}{t} … 未対応のためスキップ")


# ---------------------------------------------------------------- バッチ本体
def run(batch: dict, rows: list, common: dict, drv: WebDriverHTTP, out_dir: str,
        id_col: str, log=print, stop_on_error: bool = False) -> list:
    setup = batch.get("setup", [])
    loop = batch.get("loop", [])
    recover = batch.get("recover", [])
    teardown = batch.get("teardown", [])
    results = []

    log(f"── セットアップ（{len(setup)} ステップ）──")
    for i, st in enumerate(setup, 1):
        exec_step(drv, st, common, out_dir, log=log, tag=f"[setup {i}/{len(setup)}] ")

    total = len(rows)
    for n, row in enumerate(rows, 1):
        rid = str(row.get(id_col, "")).strip()
        if str(row.get("skip") or "").strip():
            log(f"[{n}/{total}] {rid} … スキップ（skip 列指定）")
            results.append({"ID": rid, "結果": "スキップ", "理由": "", "エビデンス": ""})
            continue
        values = dict(common)
        values.update(row)
        log(f"── [{n}/{total}] {rid} 開始 ──")
        shot = ""
        try:
            for i, st in enumerate(loop, 1):
                exec_step(drv, st, values, out_dir, log=log,
                          tag=f"[{n}/{total} step {i}/{len(loop)}] ")
                if st.get("type") == "screenshot":
                    shot = fill_value(st.get("name", ""), values)
            results.append({"ID": rid, "結果": "成功", "理由": "", "エビデンス": shot})
            log(f"── [{n}/{total}] {rid} ✅ 成功 ──")
        except Exception as e:
            reason = str(e)[:300]
            log(f"── [{n}/{total}] {rid} ❌ 失敗: {reason} ──")
            try:
                drv.screenshot(os.path.join(out_dir, f"fail_{rid}.png"))
            except Exception:
                pass
            results.append({"ID": rid, "結果": "失敗", "理由": reason, "エビデンス": ""})
            if stop_on_error:
                break
            for i, st in enumerate(recover, 1):
                try:
                    exec_step(drv, st, values, out_dir, log=log,
                              tag=f"[recover {i}/{len(recover)}] ")
                except Exception:
                    pass

    for i, st in enumerate(teardown, 1):
        try:
            exec_step(drv, st, common, out_dir, log=log,
                      tag=f"[teardown {i}/{len(teardown)}] ")
        except Exception:
            pass
    return results


# ---------------------------------------------------------------- trace 出力
def write_trace(trace: list, path: str, batch_title: str) -> str:
    """PAD に書き写すための「HTTP 呼び出しの実物」を Markdown で出力する。"""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    lines = [
        f"# PAD 手順書（自動生成）: {batch_title}",
        "",
        "各行が PAD の「Web サービスの呼び出し」1 アクションに対応する。",
        "URL の `{session}` は、最初の POST /session の応答から取り出した `value.sessionId` を入れる。",
        "秘密情報は `{{SECRET:...}}` のまま記載しているので、PAD 側で資格情報の変数に置き換えること。",
        "",
        "| # | メソッド | URL | 本文（JSON） | 意味 |",
        "|---|---|---|---|---|",
    ]
    import re
    for i, c in enumerate(trace, 1):
        # 実セッション ID を {session} に伏せる（毎回変わる値なので手順書には残さない）
        path_disp = re.sub(r"^/session/[^/]+", "/session/{session}", c["path"])
        body = c["body"]
        if body is None:
            body_disp = "（なし）"
        elif isinstance(body, dict) and "script" in body:
            # JS 本文は全ステップ共通なので、変わる部分（args）だけを載せる
            s = json.dumps(body.get("args", []), ensure_ascii=False)
            body_disp = "`script`=共通JS, `args`=" + "`" + s.replace("|", "\\|") + "`"
        else:
            s = json.dumps(body, ensure_ascii=False)
            body_disp = "`" + s.replace("|", "\\|") + "`"
        lines.append(f"| {i} | {c['method']} | `{path_disp}` | {body_disp} | {c['note']} |")
    lines += [
        "",
        "## 共通で使う JavaScript（`/execute/sync` の `script` に入れる）",
        "",
        "```javascript",
        JS_ACT.strip(),
        "```",
        "",
        "PAD では上記を 1 つのテキスト変数に入れておき、`args` だけを差し替える。",
        "`args` は `[[セレクタ候補の配列], \"click\" か \"fill\", 入力値]` の形。",
    ]
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return os.path.abspath(path)


def _robin_js_chunks(js: str, width: int = 100, var: str = "JsAct") -> list:
    """長い 1 行は PAD への貼り付けで無視されるため、JS を短い行に分割して連結する。

      SET JsAct TO $'''<1つ目>'''
      SET JsAct TO $'''%JsAct%<2つ目>'''   ← %JsAct% で前の内容に継ぎ足す

    分割位置が単引用符に隣接すると `''''` のような紛らわしい並びになるため、
    境界が `'` に当たらないよう 1 文字ずつずらす。"""
    chunks, i = [], 0
    while i < len(js):
        end = min(i + width, len(js))
        while end < len(js) and (js[end - 1] == "'" or js[end] == "'"):
            end += 1
        chunks.append(js[i:end])
        i = end
    lines = []
    for n, c in enumerate(chunks):
        head = "" if n == 0 else f"%{var}%"
        lines.append(f"SET {var} TO $'''{head}{c}'''")
    return lines


def _robin_safe_selector(sel: str) -> str:
    """Robin の $'''…''' リテラルには**単引用符を入れられない**（PAD が黙って無視する）。
    そこで `xpath///*[@id="X"]` のような形は、引用符の要らない `id/X` に変換する。
    それでも引用符が残る候補は Robin 生成時に落とす（_robin_filter_candidates）。"""
    m = re.match(r'^xpath//\*\[@id=[\'"]([^\'"]+)[\'"]\]$', sel)
    if m:
        return "id/" + m.group(1)
    m = re.match(r'^xpath///\*\[@id=[\'"]([^\'"]+)[\'"]\]$', sel)
    if m:
        return "id/" + m.group(1)
    # aria/名前[role="link"] のような属性の付いた形は、名前の部分しか使わない
    # （共通 JavaScript が [ 以降を切り落とす）。ここで先に切っておけば、
    # 二重引用符が理由で候補ごと落ちるのを避けられる。
    if sel.startswith("aria/") and "[" in sel:
        return "aria/" + sel[5:].split("[")[0].strip()
    return sel


def _is_unique_id(sel: str) -> bool:
    """id 1 つだけで要素を指す候補か。#foo や id/foo を指す。

    #foo .bar のように他の条件が付くもの、xpath/… や pierce/… は対象外。
    xpath///*[@id="foo"] は _robin_safe_selector が id/foo に直している。"""
    if sel.startswith("id/"):
        return len(sel) > 3
    if not sel.startswith("#"):
        return False
    body = sel[1:]
    return bool(body) and not any(ch in body for ch in " >+~,.:[")


def _robin_filter_candidates(cands: list) -> list:
    """Robin リテラルや JSON 本文に入れられない候補を落とす。

    * 単引用符 … Robin の $'''…''' に入れると PAD が黙って無視する
    * 二重引用符 … 本文は {"script": "…", "args": […]} という JSON なので、
      候補の中に生の " があるとそこで文字列が閉じ、WebDriver が
      「invalid argument: missing command parameters」を返す

    そのうえで、**id で指す候補を先頭に寄せる**。録画は aria/名前 を先に出すが、
    同じ名前が画面に複数あると別の要素に当たる。押しても何も起きない要素でも
    クリックは成功するので、そのまま先へ進んで後のステップで落ちる。
    id はページ内で一意なので、こちらを先に試すほうが確実。
    id が動的に変わるサイトでも、当たらなければ次の候補へ落ちるだけ。

    すべて落ちてしまう場合は、CSS の id セレクタなど代替を残せないか呼び出し側で確認する。"""
    out = []
    for x in cands:
        c = _robin_safe_selector(x)
        if "'" in c or '"' in c:
            continue
        out.append(c)
    out.sort(key=lambda c: 0 if _is_unique_id(c) else 1)
    return out


def _robin_col_var(col: str, cols: list) -> str:
    """列名 → Robin の変数名（ASCII）。%Row['列名']% はリテラル内に単引用符が入り
    PAD が貼り付けを無視するため、ループ先頭で変数に取り出して %Col1% の形で使う。

    Col 番号は「ID 列を必ず Col1」にそろえる（write_robin が cols を id_col で
    事前に埋める）。以降は録画での出現順。"""
    if col not in cols:
        cols.append(col)
    return f"%Col{cols.index(col) + 1}%"


def _to_robin_var(text: str, cols: list) -> str:
    """{{列名}} を Robin の変数参照 %Col1% 等に変換する（{{SECRET:…}} は対象外）。"""
    return re.sub(r"\{\{(?!SECRET:)(\w+)\}\}",
                  lambda m: _robin_col_var(m.group(1), cols), str(text))


def _robin_str(s: str) -> str:
    """Robin の文字列リテラル。実機で確認した規則:
      * バックスラッシュは `\\\\` に二重化する（`\\%` は「エスケープされた %」と解釈され、
        変数展開の `%` が対応しなくなって貼り付けが無視される）
      * 単引用符は `\\'` にエスケープする（生のままだと貼り付けが無視される）
    なお `%…%` は変数展開なので、そのまま埋め込みたい値に `%` を含めないこと。"""
    return "$'''" + s.replace("\\", "\\\\").replace("'", "\\'") + "'''"


def _download_dir(out_dir: str, download_dir: str) -> tuple:
    """ダウンロードの受け取り先を、Robin 用と JSON 用の 2 つの形で返す。

    2 行を別々に書くと片方だけ直して食い違う。ここでまとめて作る。
    指定が無ければ BaseDir の下の download を使う。"""
    sep = chr(92)
    base = (download_dir or (out_dir.rstrip(sep) + sep + "download")).rstrip(sep)
    return base, base.replace(sep, sep * 2)


# エビデンス名に差し込める記号。@ で囲むのは、正規表現のメタ文字を避けるため
# （{ID} だと { がメタ文字になり、Text.Replace の正規表現版で意図せず効く）。
_NAME_MARKS = (("@ID@", "RowId"), ("@KEY@", "RowKey"), ("@STAMP@", "Stamp"))


def _name_expand(fmt: str, var: str, indent: str) -> list:
    """名前テンプレートの @ID@ などを、その行の値に置き換える行を返す。

    テンプレートは先頭の設定ブロックに置きたいが、%RowId% は明細を読んでから
    でないと値が入らない。先頭では記号のまま持っておき、1 件ごとにここで
    実際の値へ置き換える。テンプレートに出てこない記号の置換は出さない。"""
    out = []
    for mark, src in _NAME_MARKS:
        if mark not in fmt:
            continue
        out.append(f"{indent}Text.Replace.ReplaceTextWithRegex Text: {var} "
                   f"TextToFind: {_robin_str(mark)} IgnoreCase: False "
                   f"ReplaceWith: {src} ActivateEscapeSequences: False "
                   f"Result=> {var}")
    return out


_COL_MARK = re.compile(r"\{\{(?!SECRET:)(\w+)\}\}")


def shot_fmt(shot: str) -> str:
    """エビデンスのファイル名の {{列名}} を @列名@ に置き換えた形（冒頭の ShotNameFmt に書く形）。

    冒頭ではまだ明細を読んでいないので、%Col1% のような変数にはできない。
    {{…}} のまま書くと PAD が貼り付けを無視するおそれがある（生成時の点検でも警告になる）。
    @列名@ にしておき、1 件ごとにその行の値へ置き換える（@ID@ などと同じ扱い）。"""
    return _COL_MARK.sub(lambda m: "@" + m.group(1) + "@", str(shot))


def _shot_cols_expand(shot: str, var: str, indent: str, cols: list) -> list:
    """エビデンスのファイル名の @列名@ を、その行の列の値に置き換える行を返す。"""
    out, seen = [], []
    for m in _COL_MARK.finditer(str(shot)):
        c = m.group(1)
        if c in seen:
            continue
        seen.append(c)
        out.append(f"{indent}Text.Replace.ReplaceText Text: {var} TextToFind: {_robin_str('@' + c + '@')} "
                   f"IgnoreCase: False ReplaceWith: {_robin_str(_to_robin_var('{{' + c + '}}', cols))} "
                   "ActivateEscapeSequences: False ComparisonType: Text.TextComparisonType.Ordinal "
                   f"Result=> {var}")
    return out


# 共有フォルダ（Box Drive・OneDrive・ファイルサーバーなど、パソコンからフォルダとして見える場所）
# へのコピー。バッチ定義の options に置くフォルダ（shareFolder）と置くもの（shareShots /
# shareDownloads）を持たせ、置き場所（ShareRoot）は PC ごとの設定にする。
# 同期ソフトがアップロードするので、Robin は Box か OneDrive かを知らなくてよい。
SHARE_COL = "共有フォルダ"
SHARE_WARN_BAD = "置けませんでした"


SHARE_WAIT_DEFAULT = 3
SHARE_TRIES_DEFAULT = 5
SHARE_PENDING_HEAD = "結果ファイル,ID,コピー元,置き場所,記録日時"
SHARE_WARN_NOTFOUND = "共有フォルダに置けませんでした（フォルダが見つかりません）："
SHARE_WARN_COPY = "共有フォルダに置けませんでした（コピーに失敗）："


def _clamp_int(v, lo: int, hi: int, default: int) -> int:
    try:
        n = int(str(v).strip())
    except (TypeError, ValueError):
        return default
    return min(max(n, lo), hi)


def share_wait_of(batch: dict) -> tuple:
    """共有フォルダが見つからないときの待ち方（秒・回数）。既定は 3 秒を最大 5 回。"""
    o = (batch or {}).get("options") or {}
    return (_clamp_int(o.get("shareWait"), 1, 60, SHARE_WAIT_DEFAULT),
            _clamp_int(o.get("shareTries"), 0, 10, SHARE_TRIES_DEFAULT))


def share_of(batch: dict):
    """バッチ定義の共有フォルダの設定。置くフォルダが無いか、置くものが無ければ None。"""
    o = (batch or {}).get("options") or {}
    folder = base_rel(o.get("shareFolder"))
    shots = bool(o.get("shareShots", True))
    downloads = bool(o.get("shareDownloads", False))
    if not folder or not (shots or downloads):
        return None
    wait, tries = share_wait_of(batch)
    return {"folder": folder, "shots": shots, "downloads": downloads, "wait": wait, "tries": tries,
            "check": bool(o.get("shareCheck", False))}


def run_mark_name(own_res: str) -> str:
    """流している最中の印のファイルの名前（このフローの結果ファイル名から作る）。"""
    stem = own_res[:-4] if own_res.lower().endswith(".csv") else own_res
    return stem + "_実行状況.txt"


def share_pending_name(own_res: str) -> str:
    """まだ置けていないファイルの一覧の名前（このフローの結果ファイル名から作る。フローごとに分ける）。"""
    stem = own_res[:-4] if own_res.lower().endswith(".csv") else own_res
    return stem + "_共有フォルダ未配置.csv"


_HOME_CMD = "powershell -NoProfile -Command [Console]::Write($env:USERPROFILE)"


def _robin_share_start(ind: str) -> list:
    """始める前に、この PC に共有フォルダの置き場所があるかを確かめる。無ければ Halt。

    置き場所が空の PC で黙って飛ばすと、置いたつもりで置かれていないことになる。
    先頭の ~ は、この PC のユーザーのフォルダ（C:\\Users\\社員番号）に読み替える。
    チームで同じ Robin を使うとき、社員番号の違いを吸収するため。"""
    i2, i3 = ind + "    ", ind + "        "
    return [
        f"{ind}# 共有フォルダの置き場所が、この PC にあるかを始める前に確かめる",
        f"{ind}IF ShareRoot = {_robin_str('')} THEN",
        f"{i2}SET Halt TO True",
        f"{i2}SET HaltReason TO " + _robin_str(
            "この PC では共有フォルダの置き場所が設定されていません。変換器の「PAD 実行 PC の設定」で"
            "入れて変換し直すか、Robin 冒頭の ShareRoot を直してください"),
        f"{ind}ELSE",
        f"{i2}# 先頭の ~ を、この PC のユーザーのフォルダ（C:\\\\Users\\\\社員番号）に読み替える",
        f"{i2}SET HomeCmd TO {_robin_str(_HOME_CMD)}",
        _dos("HomeCmd", "UserHome", "HomeErr", "HomeExit", 60, i2),
        f"{i2}Text.Replace.ReplaceText Text: ShareRoot TextToFind: $'''~\\\\''' IgnoreCase: False "
        "ReplaceWith: $'''%UserHome%\\\\''' ActivateEscapeSequences: False "
        "ComparisonType: Text.TextComparisonType.Ordinal Result=> ShareRoot",
        f"{i2}SET ShareRootOk TO False",
        f"{i2}IF (Folder.IfFolderExists.Exists Path: ShareRoot) THEN",
        f"{i3}SET ShareRootOk TO True",
        f"{i2}END",
        f"{i2}IF ShareRootOk = False THEN",
        f"{i3}SET Halt TO True",
        f"{i3}SET HaltReason TO " + _robin_str(
            "共有フォルダの置き場所が見つかりません：%ShareRoot%。Box Drive・OneDrive などが"
            "動いているか、置き場所が合っているかを確かめてください"),
        f"{i2}END",
        f"{ind}END",
    ]


def _robin_share_dir(fmt: str, cols: list, ind: str) -> list:
    """1 件ごとに、その行の共有フォルダ（ShareDir）を決める。@ID@ などと @列名@ を値に置き換える。"""
    out = [f"{ind}# 共有フォルダ（この件のファイルをコピーする先）。フォルダは作らない",
           f"{ind}SET ShareDir TO ShareFmt"]
    out += _name_expand(fmt, "ShareDir", ind)
    out += _shot_cols_expand(fmt, "ShareDir", ind, cols)
    out += [f"{ind}SET ShareDir TO $'''%ShareRoot%\\\\%ShareDir%'''",
            f"{ind}SET ShareWarn TO {_robin_str('')}"]
    return out


def _robin_share_vars(wait: int, tries: int, own_res: str) -> list:
    """共有フォルダの待ち方と、まだ置けていないファイルの一覧の場所（冒頭に置く）。"""
    return ["# 共有フォルダが見つからないときは、ShareWaitSec 秒待って確かめ直す（最大 ShareTries 回）。",
            "# Box Drive は、その PC で開いたことのないフォルダを読み込むのに時間がかかる。",
            "# 変えるときは変換器の「共有フォルダが見つからないとき」で変換し直す",
            f"SET ShareWaitSec TO {wait}",
            f"SET ShareTries TO {tries}",
            "# まだ置けていないファイルの一覧（このフローの分。流すたびに作り直す）。流し終わりにもう一度試し、",
            "# それでも置けないものが残る（手で置くときの手がかり）",
            f"SET SharePending TO {_robin_str('%BaseDir%' + chr(92) + share_pending_name(own_res))}",
            f"SET ResultName TO {_robin_str(own_res)}"]


def _robin_share_find(ind: str) -> list:
    """共有フォルダ（ShareDir）があるかを確かめる。見つかれば ShareFound = True。

    Box Drive などは、その PC で開いたことのないフォルダを、あとから読みに行く。実機で、
    チームメンバーの PC で開いたことのない商談フォルダが「無い」と判定され、置けなかった
    （エクスプローラーでは開けた）。見つからないときは、中を見に行って読み込ませ、
    ShareWaitSec 秒待ってから確かめ直す（最大 ShareTries 回。既定は 3 秒を 5 回）。"""
    i2, i3, i4, i5 = ind + "    ", ind + "        ", ind + "            ", ind + "                "
    return ([f"{ind}SET ShareFound TO False",
             f"{ind}SET ShareTry TO 0",
             f"{ind}LOOP WHILE ShareFound = False AND ShareTry <= ShareTries",
             f"{i2}IF (Folder.IfFolderExists.Exists Path: ShareDir) THEN",
             f"{i3}SET ShareFound TO True",
             f"{i2}ELSE",
             f"{i3}IF ShareTry < ShareTries THEN",
             f"{i4}# 開いたことのないフォルダは、中を見に行くと読み込まれる。待って確かめ直す",
             f"{i4}SET ShareListErr TO False",
             f"{i4}" + _folder_get_sorted("ShareDir", "$" + Q_ + "*.*" + Q_, "ShareList")]
            + _robin_on_error(i4, "ShareListErr")
            + [f"{i4}LOOP ShareW FROM 1 TO ShareWaitSec STEP 1",
               f"{i5}WAIT 1",
               f"{i4}END",
               f"{i3}END",
               f"{i3}SET ShareTry TO ShareTry + 1",
               f"{i2}END",
               f"{ind}END"])


def _robin_share_copy(files: str, src: str, ind: str) -> list:
    """ファイルを共有フォルダへコピーする（同じ名前は上書き）。実機の Box Drive で確かめた書き方。

    置けなくても件は「成功」のまま、理由と結果 CSV の「共有フォルダ」の列に残す。
    「失敗」にすると、再実行で EDI の操作（注文受諾など）からやり直すことになるため。
    置けなかったファイルは、まだ置けていないファイルの一覧に書き、流し終わりにもう一度試す。"""
    cap = _GEN.get("share_cap")
    if not cap:
        return []
    i2, i3, i4 = ind + "    ", ind + "        ", ind + "            "
    pend = [f"{{i}}File.WriteText File: SharePending TextToWrite: "
            "$'''%ResultName%,%RowId%,\"%ShareSrc%\",\"%ShareDir%\",%RecStamp%''' "
            "AppendNewLine: True IfFileExists: File.IfFileExists.Append Encoding: File.FileEncoding.UTF8"]
    return ([f"{ind}# 共有フォルダへコピーする（置けなくても件は成功のまま、理由と一覧に残す）",
             f"{ind}SET ShareSrc TO {src}"]
            + _robin_share_find(ind)
            + [f"{ind}IF ShareFound THEN",
               f"{i2}SET ShareErr TO False",
               f"{i2}File.Copy Files: {files} Destination: ShareDir IfFileExists: File.IfExists.Overwrite "
               "CopiedFiles=> ShareCopied"]
            + _robin_on_error(i2, "ShareErr")
            + [f"{i2}IF ShareErr THEN",
               f"{i3}SET ShareWarn TO " + _robin_str(SHARE_WARN_COPY + "%ShareDir%"),
               f"{i3}SET {cap} TO {_robin_str(SHARE_WARN_BAD)}"]
            + [p.format(i=i3) for p in pend]
            + [f"{i2}ELSE",
               f"{i3}IF ShareWarn = {_robin_str('')} THEN",
               f"{i4}SET {cap} TO " + _robin_str('"%ShareDir%"'),
               f"{i3}END",
               f"{i2}END",
               f"{ind}ELSE",
               f"{i2}SET ShareWarn TO " + _robin_str(SHARE_WARN_NOTFOUND + "%ShareDir%"),
               f"{i2}SET {cap} TO {_robin_str(SHARE_WARN_BAD)}"]
            + [p.format(i=i2) for p in pend]
            + [f"{ind}END"])


def _robin_share_precheck(fmt: str, cols: list, details_from_result: bool, key_ref: str,
                          xlsx: bool) -> list:
    """流し始めに（ブラウザーを開く前に）、全件の共有フォルダを見に行く。

    Box Drive は、その PC で開いたことのないフォルダをあとから読み込む。先に見に行っておくと、
    実際に置くときに「見つかりません」になりにくい。同じフォルダは 1 回だけ見る。
    1 件ごとに、1 秒で自動的に閉じるメッセージで進み具合を出す（実機で確かめた書き方）。
    見つからないフォルダが残ったら一覧を出し、［はい］続ける／［いいえ］やめる、と聞く。"""
    i1, i2, i3, i4 = "    ", "        ", "            ", "                "
    E = _robin_str("")
    out = ["# ================= 共有フォルダを確かめる（ブラウザーを開く前に全件）=================",
           "# 開いたことのないフォルダは、見に行くと Box Drive が読み込む。置くときに見つからないことを減らす。",
           "# 見つからないフォルダが残ったら一覧を出して、続けるかを聞く",
           "IF Halt = False THEN",
           f"{i1}SET ChkTotal TO 0",
           f"{i1}LOOP FOREACH Row IN Rows",
           f"{i2}SET ChkTotal TO ChkTotal + 1",
           f"{i1}END",
           f"{i1}SET ChkIdx TO 0",
           f"{i1}SET ChkSeen TO {_robin_str('|')}",
           f"{i1}SET ChkMissN TO 0",
           f"{i1}SET ChkMiss TO {E}"]
    if xlsx:
        out.append(f"{i1}SET EmptyRun TO 0")
    out += [f"{i1}LOOP FOREACH Row IN Rows",
            f"{i2}SET ChkIdx TO ChkIdx + 1",
            "@@COLVARS@@",
            f"{i2}SET RowId TO Col1",
            f"{i2}SET RowKey TO {key_ref}",
            f"{i2}# 流さない件（飛ばす件・前回成功のまま残す件）は見ない"]
    if details_from_result:
        out += [f"{i2}IF Row['結果'] <> {_robin_str('成功')} THEN",
                f"{i3}NEXT LOOP",
                f"{i2}END"]
    else:
        out += [f"{i2}IF Row['skip'] <> {E} THEN",
                f"{i3}NEXT LOOP",
                f"{i2}END"]
    out += [f"{i2}IF RetryMode THEN",
            f"{i3}Text.Replace.ReplaceText Text: PrevOkIds TextToFind: {_robin_str(',%RowId%,')} "
            "IgnoreCase: False ReplaceWith: $'''%''%''' ActivateEscapeSequences: False "
            "ComparisonType: Text.TextComparisonType.Ordinal Result=> PrevOkRep",
            f"{i3}IF PrevOkRep <> PrevOkIds THEN",
            f"{i4}NEXT LOOP",
            f"{i3}END",
            f"{i2}END"]
    out += _robin_share_dir(fmt, cols, i2)
    out += [f"{i2}# 同じフォルダは 1 回だけ見る",
            f"{i2}Text.Replace.ReplaceText Text: ChkSeen TextToFind: $'''|%ShareDir%|''' IgnoreCase: False "
            "ReplaceWith: $'''%''%''' ActivateEscapeSequences: False "
            "ComparisonType: Text.TextComparisonType.Ordinal Result=> ChkSeenRep",
            f"{i2}IF ChkSeenRep = ChkSeen THEN",
            f"{i3}SET ChkSeen TO $'''%ChkSeen%%ShareDir%|'''",
            f"{i3}Display.ShowMessageDialog.ShowMessageWithTimeout Title: {_robin_str('共有フォルダの確認')} "
            f"Message: {_robin_str('共有フォルダを確かめています：全 %ChkTotal% 件中 %ChkIdx% 件目')} "
            "Icon: Display.Icon.Information Buttons: Display.Buttons.OK "
            "DefaultButton: Display.DefaultButton.Button1 IsTopMost: True Timeout: 1 ButtonPressed=> ChkBtn"]
    out += _robin_share_find(i3)
    out += [f"{i3}IF ShareFound = False THEN",
            f"{i4}SET ChkMissN TO ChkMissN + 1",
            f"{i4}SET ChkMiss TO $'''%ChkMiss%\n%ShareDir%'''",
            _robin_log("共有フォルダが見つかりません（流し始めの確認）：%ShareDir%", i4),
            f"{i3}END",
            f"{i2}END",
            f"{i1}END",
            _robin_log("共有フォルダの確認：見つからない %ChkMissN% 件", i1),
            f"{i1}IF ChkMissN > 0 THEN",
            f"{i2}Display.ShowMessageDialog.ShowMessage Title: {_robin_str('共有フォルダの確認')} Message: "
            + _robin_str("見つからない共有フォルダが %ChkMissN% 件あります。\n%ChkMiss%\n\n"
                         "［はい］このまま続ける（置けなかったものは、流し終わりにもう一度試す）\n"
                         "［いいえ］やめる（エクスプローラーでフォルダを開いてから、流し直す）")
            + " Icon: Display.Icon.Warning Buttons: Display.Buttons.YesNo "
            "DefaultButton: Display.DefaultButton.Button1 IsTopMost: True ButtonPressed=> ChkAns",
            f"{i2}IF ChkAns <> {_robin_str('Yes')} THEN",
            f"{i3}SET Halt TO True",
            f"{i3}SET HaltReason TO {_robin_str('流し始めの確認で、見つからない共有フォルダがあったのでやめました')}",
            f"{i2}END",
            f"{i1}END",
            "END"]
    return out


def _robin_share_pending_head(ind: str) -> list:
    """まだ置けていないファイルの一覧を、列名の行だけにして作り直す（流し始めに 1 回）。"""
    return [f"{ind}# まだ置けていないファイルの一覧を作り直す（前に流したときの残りは消える）",
            f"{ind}File.WriteText File: SharePending TextToWrite: {_robin_str(SHARE_PENDING_HEAD)} "
            "AppendNewLine: True IfFileExists: File.IfFileExists.Overwrite Encoding: File.FileEncoding.UTF8"]


def _robin_log(text: str, ind: str) -> str:
    return (f"{ind}File.WriteText File: LogFile TextToWrite: {_robin_str(text)} "
            "AppendNewLine: True IfFileExists: File.IfFileExists.Append Encoding: File.FileEncoding.UTF8")


def _robin_result_fix(ind: str) -> list:
    """置き直せた件の、結果 CSV の行を直す（理由の「置けませんでした」を消し、共有フォルダの列を置いた場所に）。

    PRes（結果ファイルの名前）・PId（ID）・ShareDir（置いた場所）の行を書き換える。
    結果 CSV を Excel で開いていると書けないので、そのときはログに残して先へ進む。"""
    i2, i3, i4, i5 = ind + "    ", ind + "        ", ind + "            ", ind + "                "
    rep = ("{i}Text.Replace.ReplaceText Text: ResLn TextToFind: {find} IgnoreCase: False "
           "ReplaceWith: {to} ActivateEscapeSequences: False "
           "ComparisonType: Text.TextComparisonType.Ordinal Result=> ResLn")
    E = "$'''%''%'''"
    out = [f"{ind}SET ResPath TO $'''%BaseDir%\\\\%PRes%'''",
           f"{ind}SET ResHas TO False",
           f"{ind}IF (File.IfFile.Exists File: ResPath) THEN",
           f"{i2}SET ResHas TO True",
           f"{ind}END",
           f"{ind}IF ResHas THEN",
           f"{i2}SET ResErr TO False",
           f"{i2}File.ReadTextFromFile.ReadTextAsList File: ResPath "
           "Encoding: File.TextFileEncoding.UTF8 Contents=> ResLines"]
    out += _robin_on_error(i2, "ResErr")
    out += [f"{i2}IF ResErr = False THEN",
            f"{i3}SET ResFirst TO True",
            f"{i3}LOOP FOREACH ResLine IN ResLines",
            f"{i4}SET ResLn TO ResLine",
            f"{i4}# この件の行（「ID,」で始まる行）だけを直す",
            f"{i4}SET ResHead TO $'''<<%ResLn%'''",
            f"{i4}Text.Replace.ReplaceText Text: ResHead TextToFind: $'''<<%PId%,''' IgnoreCase: False "
            f"ReplaceWith: {E} ActivateEscapeSequences: False "
            "ComparisonType: Text.TextComparisonType.Ordinal Result=> ResHeadRep",
            f"{i4}IF ResHeadRep <> ResHead THEN",
            rep.format(i=i5, find=_robin_str(SHARE_WARN_NOTFOUND + "%ShareDir%"), to=E),
            rep.format(i=i5, find=_robin_str(SHARE_WARN_COPY + "%ShareDir%"), to=E),
            rep.format(i=i5, find=_robin_str(',"' + SHARE_WARN_BAD + '"'), to=_robin_str(',"%ShareDir%"')),
            rep.format(i=i5, find=_robin_str("," + SHARE_WARN_BAD), to=_robin_str(',"%ShareDir%"')),
            f"{i4}END",
            f"{i4}IF ResLn <> {_robin_str('')} THEN",
            f"{i5}SET ResWErr TO False",
            f"{i5}IF ResFirst THEN",
            f"{i5}    File.WriteText File: ResPath TextToWrite: ResLn AppendNewLine: True "
            "IfFileExists: File.IfFileExists.Overwrite Encoding: File.FileEncoding.UTF8"]
    out += _robin_on_error(i5 + "    ", "ResWErr")
    out += [f"{i5}    SET ResFirst TO False",
            f"{i5}ELSE",
            f"{i5}    File.WriteText File: ResPath TextToWrite: ResLn AppendNewLine: True "
            "IfFileExists: File.IfFileExists.Append Encoding: File.FileEncoding.UTF8"]
    out += _robin_on_error(i5 + "    ", "ResWErr")
    out += [f"{i5}END",
            f"{i5}IF ResWErr THEN",
            f"{i5}    SET ResFixErr TO True",
            f"{i5}END",
            f"{i4}END",
            f"{i3}END",
            f"{i2}END",
            f"{ind}END"]
    return out


def _robin_share_redo(ind: str) -> list:
    """流し終わりに、まだ置けていないファイルの一覧を、もう一度共有フォルダへ置く。

    流しているあいだに Box Drive が追いつくことが多いので、最後にまとめて試し直す。置けたものは一覧から消し、
    その件のファイルが全部置けたら、結果 CSV の行も直す。コピー元が無くなっていたら一覧から外す。
    結果: PendDone（置けた）・PendLeft（まだ置けない）・PendGone（コピー元が無く外した）。"""
    i2, i3, i4, i5, i6 = (ind + "    ", ind + "        ", ind + "            ",
                          ind + "                ", ind + "                    ")
    keyed = ("{i}Text.Replace.ReplaceText Text: {var} TextToFind: PKey IgnoreCase: False "
             "ReplaceWith: $'''%''%''' ActivateEscapeSequences: False "
             "ComparisonType: Text.TextComparisonType.Ordinal Result=> {res}")
    out = [f"{ind}SET PendDone TO 0",
           f"{ind}SET PendLeft TO 0",
           f"{ind}SET PendGone TO 0",
           f"{ind}SET ResFixErr TO False",
           f"{ind}SET PendHas TO False",
           f"{ind}IF (File.IfFile.Exists File: SharePending) THEN",
           f"{i2}SET PendHas TO True",
           f"{ind}END",
           f"{ind}IF PendHas THEN",
            f"{i2}SET PendErr TO False",
            f"{i2}File.ReadFromCSVFile.ReadCSV CSVFile: SharePending "
            "Encoding: File.CSVEncoding.UTF8 TrimFields: True FirstLineContainsColumnNames: True "
            "ColumnsSeparator: File.CSVColumnsSeparator.Comma CSVTable=> PendRows"]
    out += _robin_on_error(i2, "PendErr")
    out += [f"{i2}IF PendErr THEN",
            _robin_log("まだ置けていないファイルの一覧（%SharePending%）を読めませんでした", i3),
            f"{i2}ELSE",
            f"{i3}SET PendOkKeys TO {_robin_str(',')}",
            f"{i3}SET PendLeftKeys TO {_robin_str(',')}",
            f"{i3}# 一覧は読み込んだので、まだ置けないものだけを書き直す",
            f"{i3}File.WriteText File: SharePending TextToWrite: {_robin_str(SHARE_PENDING_HEAD)} "
            "AppendNewLine: True IfFileExists: File.IfFileExists.Overwrite Encoding: File.FileEncoding.UTF8",
            f"{i3}LOOP FOREACH PendRow IN PendRows",
            f"{i4}SET PRes TO PendRow['結果ファイル']",
            f"{i4}SET PId TO PendRow['ID']",
            f"{i4}SET PSrc TO PendRow['コピー元']",
            f"{i4}SET ShareDir TO PendRow['置き場所']",
            f"{i4}SET PStamp TO PendRow['記録日時']",
            f"{i4}SET PKey TO $''',%PRes%|%PId%,'''",
            f"{i4}SET PSrcOk TO False",
            f"{i4}IF (File.IfFile.Exists File: PSrc) THEN",
            f"{i5}SET PSrcOk TO True",
            f"{i4}END",
            f"{i4}IF PSrcOk = False THEN",
            f"{i5}SET PendGone TO PendGone + 1",
            _robin_log("コピー元が無いので、置き直しの一覧から外しました：%PSrc%", i5),
            f"{i4}ELSE"]
    out += _robin_share_find(i5)
    out += [f"{i5}SET PendOk TO False",
            f"{i5}IF ShareFound THEN",
            f"{i6}SET ShareErr TO False",
            f"{i6}File.Copy Files: PSrc Destination: ShareDir IfFileExists: File.IfExists.Overwrite "
            "CopiedFiles=> ShareCopied"]
    out += _robin_on_error(i6, "ShareErr")
    out += [f"{i6}IF ShareErr = False THEN",
            f"{i6}    SET PendOk TO True",
            f"{i6}END",
            f"{i5}END",
            f"{i5}IF PendOk THEN",
            f"{i6}SET PendDone TO PendDone + 1",
            f"{i6}SET PendOkKeys TO $'''%PendOkKeys%%PRes%|%PId%,'''",
            _robin_log("共有フォルダに置き直しました：%PSrc% → %ShareDir%", i6),
            f"{i5}ELSE",
            f"{i6}SET PendLeft TO PendLeft + 1",
            f"{i6}SET PendLeftKeys TO $'''%PendLeftKeys%%PRes%|%PId%,'''",
            f"{i6}File.WriteText File: SharePending TextToWrite: "
            "$'''%PRes%,%PId%,\"%PSrc%\",\"%ShareDir%\",%PStamp%''' "
            "AppendNewLine: True IfFileExists: File.IfFileExists.Append Encoding: File.FileEncoding.UTF8",
            f"{i5}END",
            f"{i4}END",
            f"{i3}END",
            f"{i3}# 置き直せた件の結果 CSV を直す（その件のファイルが全部置けたときだけ。1 件 1 回）",
            f"{i3}LOOP FOREACH PendRow IN PendRows",
            f"{i4}SET PRes TO PendRow['結果ファイル']",
            f"{i4}SET PId TO PendRow['ID']",
            f"{i4}SET ShareDir TO PendRow['置き場所']",
            f"{i4}SET PKey TO $''',%PRes%|%PId%,'''",
            keyed.format(i=i4, var="PendOkKeys", res="POkRep"),
            keyed.format(i=i4, var="PendLeftKeys", res="PLeftRep"),
            f"{i4}IF POkRep <> PendOkKeys AND PLeftRep = PendLeftKeys THEN"]
    out += _robin_result_fix(i5)
    out += [f"{i5}# 同じ件をもう一度直さないように、済んだ印を付ける",
            f"{i5}SET PendLeftKeys TO $'''%PendLeftKeys%%PRes%|%PId%,'''",
            f"{i4}END",
            f"{i3}END",
            f"{i3}IF ResFixErr THEN",
            _robin_log("結果 CSV を直せませんでした（Excel で開いていませんか）。共有フォルダには置けています", i4),
            f"{i3}END",
            _robin_log("共有フォルダの置き直し：置けた %PendDone% 件 / まだ置けない %PendLeft% 件 / "
                       "コピー元が無く外した %PendGone% 件", i3),
            f"{i2}END",
            f"{ind}END"]
    return out


def _json_path(base: str) -> str:
    """JSON の文字列に入れる Windows パス。区切り文字を重ねて渡す。

    JSON では C:\\temp の \\t がタブとして読まれる。壊れたパスを渡すと
    ブラウザーは黙って既定のフォルダに落とすので、失敗にも気づけない。
    ここで倍にしておけば、JSON の解釈を経て元のパスに戻る。"""
    sep = chr(92)
    return base.rstrip(sep).replace(sep, sep * 2) + sep * 2 + "download"


# 要素が見つかるまで待つ上限（秒）。生成物の StepWait になる。
# 要素が見つかるまで待つ上限（秒）。15 秒では足りないことがあった（実機）ので 60 秒に
STEP_WAIT = 60

# サイトの設定（バッチ定義の options に保存する。PC ではなくサイトに紐づく）
SITE_DEFAULTS = {"stepWait": STEP_WAIT, "preferClickable": True, "blurAfterFill": True,
                 "waitIdle": False}


def site_settings(batch: dict, step_wait=None, prefer_clickable=None,
                  blur_after_fill=None, wait_idle=None) -> dict:
    """サイトの設定を決める。指定 → バッチ定義の options → 既定 の順。"""
    opts = (batch or {}).get("options") or {}
    out = dict(SITE_DEFAULTS)
    for key, given in (("stepWait", step_wait), ("preferClickable", prefer_clickable),
                       ("blurAfterFill", blur_after_fill), ("waitIdle", wait_idle)):
        v = given if given is not None else opts.get(key)
        if v is None or v == "":
            continue
        if key == "stepWait":
            try:
                n = int(str(v).strip())
            except (TypeError, ValueError):
                continue
            if n >= 1:
                out[key] = n
        else:
            out[key] = bool(v)
    return out

DEFAULT_WIN_W = 1250
DEFAULT_WIN_H = 900


def _driver_dir(driver_dir: str, driver_exe: str) -> str:
    """ドライバーの置き場所（フォルダ）。指定が無ければ driver_exe のフォルダ。"""
    d = (driver_dir or "").strip()
    if not d:
        exe = (driver_exe or "").strip()
        cut = max(exe.rfind("\\"), exe.rfind("/"))
        d = exe[:cut] if cut >= 0 else ""
    return d.rstrip("\\/") or "C:\\temp"


def _clamp_max_items(n) -> int:
    """MaxItems は 1 以上の整数。数字でない・0 以下なら 1（まず 1 件で試す）。"""
    try:
        v = int(str(n).strip())
    except (TypeError, ValueError):
        return 1
    return v if v >= 1 else 1


def base_rel(v) -> str:
    """BaseDir からの名前（明細_EDI_A.xlsx、明細\\明細_EDI_A.xlsx など）に整える。

    バッチ定義には PC ごとのパスを入れない（配った先でフォルダが違うと動かない）。
    C:\\… や \\\\サーバ\\… のような絶対パス、.. を含むものは "" を返す（使わない）。"""
    t = str(v or "").strip().replace("/", "\\").strip("\\")
    if not t or re.match(r"^[A-Za-z]:", t) or str(v).strip().startswith(("\\", "/")):
        return ""
    if ".." in t.split("\\"):
        return ""
    return t


def flow_files(batch: dict, out_dir: str, details: str = "", download_dir: str = "",
               id_col: str = "") -> tuple:
    """明細・ダウンロード先・ID 列を決める。指定 → バッチ定義の options → 既定 の順。

    バッチ定義の明細ファイル名（detailsName）とダウンロードのフォルダ名（downloadFolder）は
    BaseDir からの名前なので、ここで BaseDir とつなぐ。サイトごとのフローを読み込んだとき、
    明細の名前もそのフローのものになるように、PC ではなくバッチ定義に持たせる。"""
    opts = (batch or {}).get("options") or {}
    base = str(out_dir or "").rstrip("\\/")
    if not details and base_rel(opts.get("detailsName")):
        details = base + "\\" + base_rel(opts.get("detailsName"))
    if not download_dir and base_rel(opts.get("downloadFolder")):
        download_dir = base + "\\" + base_rel(opts.get("downloadFolder"))
    if not id_col:
        id_col = str(opts.get("idCol") or "").strip()
    return details, download_dir, id_col


RESULT_DEFAULT = "pad_result.csv"
RESULT_DEFAULT_2 = "pad_result_2.csv"


def _csv_name(v) -> str:
    """BaseDir からの CSV の名前に整える（.csv が無ければ付ける。フルパスや .. は ""）。"""
    t = base_rel(v)
    if t and not t.lower().endswith(".csv"):
        t += ".csv"
    return t


def result_files(batch: dict, details_from_result: bool) -> tuple:
    """このフローの結果 CSV の名前と、前のフローの結果 CSV（明細にするとき読む）の名前。

    フローごとに結果の名前を分けると、別のフローを流しても前の結果が上書きされない。
    空なら今までどおり pad_result.csv（前の結果を読むフローは pad_result_2.csv）。
    読むファイルと書くファイルが同じだと壊れるので、そのときは書く方に _2 を付ける。"""
    o = (batch or {}).get("options") or {}
    src = _csv_name(o.get("sourceResult")) or RESULT_DEFAULT
    own = _csv_name(o.get("resultName")) or (RESULT_DEFAULT_2 if details_from_result else RESULT_DEFAULT)
    if details_from_result and own.lower() == src.lower():
        own = own[:-4] + "_2.csv"
    return own, src


_CARRY_OK = re.compile(r"^\w+$")


def carry_cols(batch: dict) -> list:
    """結果 CSV に引き継ぐ明細の列（例 商談名）。次のフローが結果 CSV を明細にするとき使える。

    「,」「、」区切りの文字か、リスト。列名に使えない文字（記号など）を含むものは使わない。"""
    raw = ((batch or {}).get("options") or {}).get("carryCols") or ""
    items = raw if isinstance(raw, list) else re.split(r"[,、，]", str(raw))
    out = []
    for c in items:
        c = str(c).strip()
        if c and _CARRY_OK.match(c) and c not in out:
            out.append(c)
    return out


def _window_size(setup: list, win_w=0, win_h=0, opts=None) -> tuple:
    """ウィンドウサイズ。指定 → バッチ定義の options → 録画の setViewport → 既定 1250×900 の順。"""
    vw = next((s for s in setup if s.get("type") == "setViewport"), {})
    opts = opts or {}

    def pick(given, saved, rec, default):
        for v in (given, saved, rec):
            try:
                n = int(str(v).strip())
            except (TypeError, ValueError):
                continue
            if n > 0:
                return n
        return default
    return (pick(win_w, opts.get("winW"), vw.get("width"), DEFAULT_WIN_W),
            pick(win_h, opts.get("winH"), vw.get("height"), DEFAULT_WIN_H))


def _robin_under_base(path_str: str, out_dir: str) -> str:
    """out_dir 配下のパスは %BaseDir% 相対のリテラルにする。

    配布時に直すのが BaseDir の 1 行だけで済むようにするため。
    out_dir の外にあるパスは絶対パスのまま出す。"""
    base = out_dir.rstrip("\\/")
    sep = "\\"
    if path_str.lower().startswith((base + sep).lower()):
        rest = path_str[len(base) + 1:]
        esc = rest.replace("\\", "\\\\").replace("'", "\\'")
        return "$'''%BaseDir%" + "\\\\" + esc + "'''"
    return _robin_str(path_str)


def _safe_comment(text: str, cols: list) -> str:
    """Robin のコメント行に出す文字列。

    {{列名}} は変数参照に変換されるが、{{SECRET:…}} は変換対象外なので
    そのまま書くと生成物に未解決のプレースホルダが残る。
    コメントに秘密情報の名前を出す必要はないため、角かっこ表記に置き換える。"""
    t = _to_robin_var(text, cols)
    t = re.sub(r"\{\{SECRET:([^}]*)\}\}", r"[SECRET:\1]", t)
    t = t.replace("{{", "[").replace("}}", "]")
    return t


# ---------------------------------------------------------------- Robin 部品
# 実機で確認した必須引数。EncodeRequestBody: False が無いと本文が URL エンコードされ、
# WebDriver が invalid argument: missing command parameters を返して何も動かない。
_WEB_FLAGS = "EncodeRequestBody: False FailOnErrorStatus: False"
# PAD の「Web サービスを呼び出す」は既定で 30 秒しか待たない。EDI の登録のあとなど、ブラウザーが
# 画面の読み込みに 30 秒以上かかると、その呼び出しが時間切れになって PAD ごと止まった（実機の納入登録）。
# ボタンは押し直さない（二重登録になる）ので、待ち時間そのものを延ばす（120 秒でも環境によって足りないおそれがあり、念のため 180 秒）。書き方は実機の PAD で確かめた
WEB_TIMEOUT = 180


def _web(url: str, method: str, body: str, resp: str, status: str,
         indent: str = "") -> str:
    """Web サービス呼び出し 1 行。body が None なら RequestBody を省く（GET/DELETE 用）。"""
    b = f"RequestBody: {body} " if body else ""
    return (f"{indent}Web.InvokeWebService.InvokeWebService Url: {url} "
            f"Method: Web.Method.{method} Accept: AppJson ContentType: AppJson "
            f"{b}ConnectionTimeout: {WEB_TIMEOUT} {_WEB_FLAGS} Response=> {resp} StatusCode=> {status}")


def _robin_shot(indent: str, file_var: str) -> list:
    """エビデンスを 1 枚に撮る。

    W3C の /screenshot は**見えている範囲だけ**を返す。縦に長い画面だと
    スクロールしないと読めないエビデンスになってしまう。

    ウィンドウを広げてから撮る手もあるが、**高さは物理画面までしか広げられない**
    （実機では 6000 を要求して 1220 が上限だった）。幅は広げられるが高さが足りない。

    そこで Chrome / Edge 独自の命令を使う。captureBeyondViewport を付けると、
    見えていない部分まで含めて 1 枚にしてくれる。実機で確認済み。
    使えないブラウザーや古い版のときは、従来の /screenshot に落ちる。
    """
    body = ('{"cmd": "Page.captureScreenshot", '
            '"params": {"format": "png", "captureBeyondViewport": true}}')
    return [
        f"{indent}SET ShotSaved TO False",
        f"{indent}IF FullShot THEN",
        f"{indent}    SET CdpBody TO $'''{body}'''",
        _web("CdpUrl", "Post", "CdpBody", "ShotResp", "ShotStatus", indent + "    "),
        f"{indent}    IF ShotStatus = 200 THEN",
        f"{indent}        Variables.ConvertJsonToCustomObject Json: ShotResp "
        f"CustomObject=> ShotObj",
        f"{indent}        SET ShotB64 TO ShotObj['value']['data']",
        f"{indent}        # 画面の切り替わりの最中だと、中身が空で返ることがある。空なら見えている範囲で撮る",
        f"{indent}        IF ShotB64 <> {_robin_str('')} THEN",
        f"{indent}            File.ConvertFromBase64 Base64Text: ShotB64 File: {file_var} "
        f"IfFileExists: File.IfExists.Overwrite",
        f"{indent}            SET ShotSaved TO True",
        f"{indent}        END",
        f"{indent}    END",
        f"{indent}END",
        f"{indent}# 全体撮影が使えなかったときは、見えている範囲だけでも残す。",
        f"{indent}IF ShotSaved = False THEN",
        _web("ShotUrl", "Get", None, "ShotResp", "ShotStatus", indent + "    "),
        f"{indent}    Variables.ConvertJsonToCustomObject Json: ShotResp "
        f"CustomObject=> ShotObj",
        f"{indent}    SET ShotB64 TO ShotObj['value']",
        f"{indent}    IF ShotB64 <> {_robin_str('')} THEN",
        f"{indent}        File.ConvertFromBase64 Base64Text: ShotB64 File: {file_var} "
        f"IfFileExists: File.IfExists.Overwrite",
        f"{indent}    END",
        f"{indent}END",
    ]


SHOT_TRIES = 3
SHOT_WARN = "エビデンスを保存できませんでした"


def _robin_shot_checked(indent: str) -> list:
    """エビデンスを撮り、画像のファイルができたかを確かめる。できていなければ 2 秒待って撮り直す。

    チームメンバーの PC で、画面の切り替わりの最中に撮ると、PAD は止まらないのに画像の
    ファイルができないことがあった（中身が空で返る）。最大 SHOT_TRIES 回撮り直し、それでも
    できなければ、件は「成功」のまま理由に残す（登録は済んでいるので、失敗にすると
    再実行で二重に登録してしまう）。撮り直したことは進捗ログに残す。"""
    i2, i3, i4 = indent + "    ", indent + "        ", indent + "            "
    out = [f"{indent}# 撮ったあとに、画像のファイルができたかを確かめる。できていなければ撮り直す（最大 {SHOT_TRIES} 回）",
           f"{indent}SET ShotOk TO False",
           f"{indent}SET ShotTry TO 0",
           f"{indent}LOOP WHILE ShotOk = False AND ShotTry < {SHOT_TRIES}",
           f"{i2}SET ShotTry TO ShotTry + 1"]
    out += _robin_shot(i2, "ShotPath")
    out += [f"{i2}IF (File.IfFile.Exists File: ShotPath) THEN",
            f"{i3}SET ShotOk TO True",
            f"{i2}ELSE",
            f"{i3}IF ShotTry < {SHOT_TRIES} THEN",
            _robin_log("[%RecStamp%] %RowId% / %RowKey% エビデンスのファイルができなかったので、"
                       "2 秒待って撮り直します（%ShotTry% 回目）", i4),
            f"{i4}WAIT 2",
            f"{i3}END",
            f"{i2}END",
            f"{indent}END",
            f"{indent}IF ShotOk = False THEN",
            f"{i2}SET ShotWarn TO {_robin_str(SHOT_WARN)}",
            _robin_log("[%RecStamp%] %RowId% / %RowKey% " + SHOT_WARN, i2),
            f"{indent}END"]
    return out


def _capture_names(batch: dict) -> list:
    """loop に出てくる capture の名前を、出た順に並べる。

    画面から読み取った値は結果 CSV の列になる。列の順番を生成の 2 か所
    （見出しと明細行）で揃える必要があるので、ここで一度だけ決める。"""
    out = []
    for st in batch.get("loop") or []:
        if st.get("type") == "capture":
            nm = str(st.get("name", "")).strip() or "取得値"
            if nm not in out:
                out.append(nm)
    return out


def _robin_assert_wait(text: str, indent: str, step_no: int,
                       cols: list, timeout: int) -> list:
    """文字が出るまで待ってから確認する。

    実サイトは、押してからサーバーの処理が終わるまで時間がかかる場面がある。
    要求 ID のポップアップのように、押した直後にはまだ出ていないものは
    1 回見ただけでは失敗になる。1 秒ごとに見直して、出たら先へ進む。
    """
    val = _to_robin_var(text, cols)
    body_args = json.dumps([[], "exists", val], ensure_ascii=False)
    note = val.replace("'", "").replace("[", "").replace("]", "")
    _ng = _robin_str("ステップ%d（完了確認: %s）画面に文字列がありません（%d 秒待機）"
                     % (step_no, note, timeout))
    return [
        f"{indent}# [{step_no}] 完了確認: {note}（最大 {timeout} 秒待つ）",
        f"{indent}SET AstFound TO False",
        f"{indent}SET AstWaited TO 0",
        f"{indent}LOOP WHILE AstFound = False AND AstWaited < {timeout}",
        f"{indent}    SET ActBody TO $'''{{\"script\": \"%JsAct%\", \"args\": {body_args}}}'''",
        _web("ExecUrl", "Post", "ActBody", "ActResp", "ActStatus", indent + "    "),
        f"{indent}    IF ActStatus = 200 THEN",
        f"{indent}        Variables.ConvertJsonToCustomObject Json: ActResp "
        f"CustomObject=> ActObj",
        f"{indent}        IF ActObj['value']['ok'] = True THEN",
        f"{indent}            SET AstFound TO True",
        f"{indent}        END",
        f"{indent}    END",
        f"{indent}    IF AstFound = False THEN",
        f"{indent}        WAIT 1",
        f"{indent}        SET AstWaited TO AstWaited + 1",
        f"{indent}    END",
        f"{indent}END",
        f"{indent}IF AstFound = False THEN",
        f"{indent}    SET RowError TO {_ng}",
        f"{indent}END",
    ]


def _robin_scroll_until(text: str, indent: str, step_no: int,
                        cols: list, tries: int) -> list:
    """文字が見つかるまでスクロールして探す。

    実 EDI の要求要約表は、スクロールしないと次の行が読み込まれない。
    一覧に検索欄も件数を増やす設定も無いので、目的の行が下の方にあると
    どうやっても見つからない。少しずつ下げながら、出てくるまで探す。

    **遡れる範囲には限りがある。** 新しい順に並ぶ一覧で他の人の分も積まれる
    画面では、時間が経つと現実的に届かなくなる。記録した番号を使う処理は、
    間を空けずに流すのが前提。
    """
    val = _to_robin_var(text, cols)
    note = val.replace("'", "").replace("[", "").replace("]", "")
    find_args = json.dumps([[], "exists", val], ensure_ascii=False)
    scroll_args = json.dumps([[], "scroll", ""], ensure_ascii=False)
    _ng = _robin_str("ステップ%d（探す: %s）%d 回スクロールしても見つかりません"
                     % (step_no, note, tries))

    def _body(args: str, ind: str) -> str:
        """本文を組み立てる。エスケープは他の生成箇所と同じ書き方にそろえる。
        流用元は indent + 4 で出すので、その分を引いて渡す。"""
        body_args = args
        indent = ind[:-4] if len(ind) >= 4 else ind
        return f"{indent}    SET ActBody TO $'''{{\"script\": \"%JsAct%\", \"args\": {body_args}}}'''"

    L = [
        f"{indent}# [{step_no}] 見つかるまでスクロールして探す: {note}（最大 {tries} 回）",
        f"{indent}SET SclFound TO False",
        f"{indent}SET SclTries TO 0",
        f"{indent}LOOP WHILE SclFound = False AND SclTries < {tries}",
    ]
    L.append(_body(find_args, indent + "    "))
    L.extend([
        _web("ExecUrl", "Post", "ActBody", "ActResp", "ActStatus", indent + "    "),
        f"{indent}    IF ActStatus = 200 THEN",
        f"{indent}        Variables.ConvertJsonToCustomObject Json: ActResp "
        f"CustomObject=> ActObj",
        f"{indent}        IF ActObj['value']['ok'] = True THEN",
        f"{indent}            SET SclFound TO True",
        f"{indent}        END",
        f"{indent}    END",
        f"{indent}    IF SclFound = False THEN",
    ])
    L.append(_body(scroll_args, indent + "        "))
    L.extend([
        _web("ExecUrl", "Post", "ActBody", "ActResp", "ActStatus", indent + "        "),
        f"{indent}        WAIT 1",
        f"{indent}        SET SclTries TO SclTries + 1",
        f"{indent}    END",
        f"{indent}END",
        f"{indent}IF SclFound = False THEN",
        f"{indent}    SET RowError TO {_ng}",
        f"{indent}END",
    ])
    return L


def _robin_capture(cands: list, var: str, indent: str, step_no: int,
                   note: str, cols: list, extract: str = "",
                   key: str = "") -> list:
    """画面の文字を読み取って変数に入れる。

    登録の結果として発番される番号（要求 ID など）は、次の処理で使う。
    結果 CSV に列として残しておけば、そのまま次のバッチの明細にできる。
    読めなかったときは失敗として記録する。空のまま先へ進むと、
    次のバッチが「番号の無い行」を処理しようとして原因が分かりにくい。

    key を渡すと、要素ではなく**画面の文字**で場所を決める。画面全体
    （iframe の中も）から key を探し、その直後を取り出す。ポップアップの
    ように要素の指定が分かりにくいものでも、見えている文字で指せる。
      extract="digits" … 直後の最初の数字の連続（他の数字が混ざらない）
      それ以外        … 直後から、空白・改行・「。」「、」まで（最大 50 字）
    """
    cands = [_to_robin_var(c, cols) for c in _robin_filter_candidates(cands)]
    note = _to_robin_var(note, cols).replace("'", "").replace("[", "").replace("]", "")
    if key:
        act = "afterDigits" if extract == "digits" else "after"
        body_args = _act_json([], act, _to_robin_var(key, cols))
    else:
        body_args = _act_json(cands, "text", "")
    _err_http = _robin_str("ステップ%d（%s）で WebDriver がエラーを返しました"
                           "（HTTP %%ActStatus%%）" % (step_no, note))
    _err_find = _robin_str(("ステップ%d（%s）で「%s」の後に読み取る文字がありません"
                            % (step_no, note, _to_robin_var(key, cols)
                               .replace("'", "")))
                           if key else
                           ("ステップ%d（%s）で読み取る場所が見つかりません"
                            % (step_no, note)))
    L = [
        f"{indent}# [{step_no}] {note}",
        f"{indent}SET ActBody TO $'''{{\"script\": \"%JsAct%\", \"args\": {body_args}}}'''",
        _web("ExecUrl", "Post", "ActBody", "ActResp", "ActStatus", indent),
        f"{indent}IF ActStatus <> 200 THEN",
        f"{indent}    SET RowError TO {_err_http}",
        f"{indent}END",
        f"{indent}IF ActStatus = 200 THEN",
        f"{indent}    Variables.ConvertJsonToCustomObject Json: ActResp CustomObject=> ActObj",
        f"{indent}    IF ActObj['value']['ok'] <> True THEN",
        f"{indent}        SET RowError TO {_err_find}",
        f"{indent}    END",
        f"{indent}    IF ActObj['value']['ok'] = True THEN",
        f"{indent}        SET {var} TO ActObj['value']['text']",
        f"{indent}    END",
        f"{indent}END",
    ]
    if extract == "digits" and not key:
        # 文章の中から番号だけを取り出す（キーを使うときは JavaScript 側で済む）。
        # 「要求IDは 131982564 です。」のように、読んだ文字がそのままでは
        # 次のバッチで使えないことがある。数字以外を落とせば番号だけ残る。
        L.append(f"{indent}# 数字以外を落として番号だけにする")
        L.append(f"{indent}Text.Replace.ReplaceTextWithRegex Text: {var} "
                 f"TextToFind: {_robin_str('[^0-9]')} IgnoreCase: False "
                 f"ReplaceWith: {_robin_str('')} "
                 f"ActivateEscapeSequences: False Result=> {var}")
    return L


# ダウンロードしたファイルを確かめる（Excel のときだけ）。ステップの "checkFile" に入れる。
#   {"cells": "L11, N11", "rule": "nonempty" | "equals" | "contains", "sheet": "", "value": ""}
# EDI 側の都合で、必要な欄が空のままの Excel が落ちてくることがある。それを「成功」にしないため。
CHECK_RULES = {"nonempty": "値がある", "equals": "次と同じ", "contains": "次を含む"}


def check_cells(text) -> list:
    """「L11, n11」→ [("L", 11), ("N", 11)]。形の合わないものは除く。"""
    out = []
    for part in re.split(r"[,、\s]+", str(text or "")):
        m = re.match(r"^([A-Za-z]{1,3})([1-9]\d{0,6})$", part)
        if m and (m.group(1).upper(), int(m.group(2))) not in out:
            out.append((m.group(1).upper(), int(m.group(2))))
    return out


def check_of(st: dict):
    """ステップの checkFile を整えて返す。セルが 1 つも無ければ None（確かめない）。
    値の % は Robin の変数の印になるので除く。「次と同じ」「次を含む」で値が空なら「値がある」にする。"""
    c = st.get("checkFile") if isinstance(st, dict) else None
    if not isinstance(c, dict):
        return None
    cells = check_cells(c.get("cells", ""))
    if not cells:
        return None
    rule = c.get("rule") if c.get("rule") in CHECK_RULES else "nonempty"
    value = str(c.get("value", "") or "").replace("%", "")
    if rule != "nonempty" and value == "":
        rule = "nonempty"
    return {"cells": ", ".join(f"{a}{r}" for a, r in cells), "rule": rule,
            "sheet": str(c.get("sheet", "") or "").replace("%", "").strip(),
            "value": value if rule != "nonempty" else ""}


DL_RENAME_TRIES = 5


def _robin_rename_retry(files: str, new_name: str, ind: str) -> list:
    """落ちてきたファイルの名前を付け替える。うまくいけば DlRnOk = True。

    落ちた直後は、ブラウザーがまだファイルをつかんでいることがある（実機の Edge で
    「ファイル名を変更できません」と出て、PAD ごと止まった。同じ名前があっても上書きはできる）。
    1 秒おきに数回試し、それでもだめなら DlRnOk = False のまま先へ進む（止めない）。"""
    i2, i3 = ind + "    ", ind + "        "
    return ([f"{ind}SET DlRnOk TO False",
             f"{ind}SET DlRnTry TO 0",
             f"{ind}LOOP WHILE DlRnOk = False AND DlRnTry < {DL_RENAME_TRIES}",
             f"{i2}SET DlRnErr TO False",
             f"{i2}File.RenameFiles.Rename Files: {files} NewName: {new_name} "
             "KeepExtension: True IfFileExists: File.IfExists.Overwrite RenamedFiles=> DlRenamed"]
            + _robin_on_error(i2, "DlRnErr")
            + [f"{i2}IF DlRnErr THEN",
               f"{i3}SET DlRnTry TO DlRnTry + 1",
               f"{i3}WAIT 1",
               f"{i2}ELSE",
               f"{i3}SET DlRnOk TO True",
               f"{i2}END",
               f"{ind}END"])


def _robin_check_file(chk: dict, ind: str, step_no: int) -> list:
    """落ちてきたファイルを Excel で開き、決めたセルを見る。外れたら _NG を付けて失敗にする。

    実機で確かめた書き方（検収状況一覧の .xls）: 画面に出さず読み取り専用で開き、
    シートを選び、セルを「書式設定されたテキスト値」（見えているとおりの文字。例 16,600）で読む。
    保護ビューの確認は出ず、閉じたあと EXCEL.EXE も残らなかった。"""
    i2, i3, i4 = ind + "    ", ind + "        ", ind + "            "
    E = _robin_str("")
    goal = {"nonempty": f"セル {chk['cells']} に値があるか",
            "equals": f"セル {chk['cells']} が「{chk['value']}」と同じか",
            "contains": f"セル {chk['cells']} に「{chk['value']}」が含まれるか"}[chk["rule"]]
    out = [
        f"{ind}# 保存したファイルを確かめる（{goal}）。",
        f"{ind}# Excel で開き、見えているとおりの文字（例 16,600）で読む。外れたら名前に _NG を付けて失敗にする",
        f"{ind}SET DlCheck TO {_robin_str(json.dumps(chk, ensure_ascii=False))}",
        f"{ind}SET ChkErr TO {E}",
        f"{ind}SET ChkXlErr TO False",
        f"{ind}SET DlPath TO DlRenamed[0].FullName",
        f"{ind}Excel.LaunchExcel.LaunchAndOpenUnderExistingProcess Path: DlPath "
        "Visible: False ReadOnly: True UseMachineLocale: False Instance=> ChkExcel",
    ]
    out += _robin_on_error(ind, "ChkXlErr")
    out += [f"{ind}IF ChkXlErr THEN",
            f"{i2}SET ChkErr TO {_robin_str('Excel で開けませんでした')}",
            f"{ind}ELSE"]
    if chk["sheet"]:
        out.append(f"{i2}Excel.SetActiveWorksheet.ActivateWorksheetByName Instance: ChkExcel "
                   f"Name: {_robin_str(chk['sheet'])}")
        no_sheet = f"「{chk['sheet']}」シートがありません"
    else:
        out.append(f"{i2}Excel.SetActiveWorksheet.ActivateWorksheetByIndex Instance: ChkExcel Index: 1")
        no_sheet = "最初のシートを選べませんでした"
    out += _robin_on_error(i2, "ChkXlErr")
    out += [f"{i2}IF ChkXlErr THEN",
            f"{i3}SET ChkErr TO {_robin_str(no_sheet)}",
            f"{i2}ELSE"]
    for col, row in check_cells(chk["cells"]):
        cell = f"{col}{row}"
        out.append(f"{i3}Excel.ReadFromExcel.ReadCell Instance: ChkExcel StartColumn: {_robin_str(col)} "
                   f"StartRow: {row} GetCellContentsMode: Excel.GetCellContentsMode.FormattedTextValues "
                   "CellValue=> ChkVal")
        if chk["rule"] == "nonempty":
            out += [f"{i3}IF ChkErr = {E} AND ChkVal = {E} THEN",
                    f"{i4}SET ChkErr TO {_robin_str(f'セル {cell} が空')}"]
        elif chk["rule"] == "equals":
            out += [f"{i3}IF ChkErr = {E} AND ChkVal <> {_robin_str(chk['value'])} THEN",
                    f"{i4}SET ChkErr TO {_robin_str('セル ' + cell + ' が「' + chk['value'] + '」ではない（%ChkVal%）')}"]
        else:
            # 含むかどうかは、探す文字を消して変わったかで見る（実機で確かめた置き換えの書き方）
            out += [f"{i3}Text.Replace.ReplaceText Text: ChkVal TextToFind: {_robin_str(chk['value'])} "
                    "IgnoreCase: False ReplaceWith: $'''%''%''' ActivateEscapeSequences: False "
                    "ComparisonType: Text.TextComparisonType.Ordinal Result=> ChkRep",
                    f"{i3}IF ChkErr = {E} AND ChkRep = ChkVal THEN",
                    f"{i4}SET ChkErr TO {_robin_str('セル ' + cell + ' に「' + chk['value'] + '」が無い（%ChkVal%）')}"]
        out.append(f"{i3}END")
    out += [f"{i2}END",
            f"{i2}Excel.CloseExcel.Close Instance: ChkExcel",
            f"{ind}END",
            f"{ind}IF ChkErr <> {E} THEN",
            f"{i2}# 外れたファイルも消さずに、名前に _NG を付けて残す（あとで見比べられるように）"]
    out += _robin_rename_retry("DlRenamed", "$'''%DlName%_NG'''", i2)
    out += [f"{i2}SET RowError TO "
            + _robin_str(f"ステップ{step_no}（ダウンロード）の確かめで外れました：%ChkErr%。"
                         "ファイルは名前に _NG を付けて残しています"),
            f"{i2}IF DlRnOk = False THEN",
            f"{i2}    SET RowError TO "
            + _robin_str(f"ステップ{step_no}（ダウンロード）の確かめで外れました：%ChkErr%。"
                         "_NG の名前に変えられなかったので、%DlName% のまま残っています"),
            f"{i2}END",
            f"{ind}END"]
    return out


def _robin_download(cands: list, name: str, indent: str, step_no: int,
                    cols: list, timeout: int = 60, save_link: bool = False,
                    check=None, share: bool = False, ev: bool = False) -> list:
    """クリックしてファイルが落ちてくるのを待ち、エビデンス名に付け替える。

    サーバーが付けるファイル名は事前に分からないので、押す前の数と比べて
    増えたものを拾う。書き込み中は .crdownload / .tmp が残るので、それが
    消えるまで待つ。両方を見ないと、始まる前に「もう無い」と判断して先へ進む。
    """
    L = []
    def A(s):
        L.append(s)
    _dlnote = _to_robin_var(cands[0], cols) if cands else ""
    A(f"{indent}# [{step_no}] ダウンロード {_dlnote}")
    if save_link:
        A(f"{indent}# 押さずに「名前を付けてリンク先を保存」と同じ取り方をする"
          "（押すと認証エラーになる画面のため。裏でリンク先を受け取って保存する）")
    A(f"{indent}# 押す前の件数を数えておき、増えたぶんを新しいファイルとみなす。")
    A(f"{indent}" + _folder_get("DlDir", "$" + Q_ + "*.*" + Q_, "DlBefore"))
    A(f"{indent}SET DlCountBefore TO DlBefore.Count")
    A(f"{indent}# Oracle EBS は、結果ファイルを渡せないとき FNDWRR.txt（中身は Authentication failed.）を返す。")
    A(f"{indent}# それが増えたら、エビデンスにせず失敗にする（認証エラーの文字を「成功」にしないため）。")
    A(f"{indent}" + _folder_get("DlDir", "$" + Q_ + "FNDWRR*.txt" + Q_, "DlErrBefore"))
    L.extend(_robin_act(cands, "saveLink" if save_link else "click", "", indent,
                        f"download {cands[0] if cands else ''}", step_no, cols))
    A(f"{indent}IF RowError = " + _robin_str("") + " THEN")
    A(f"{indent}    SET DlWait TO 0")
    A(f"{indent}    SET DlDone TO False")
    A(f"{indent}    LOOP WHILE DlDone = False")
    A(f"{indent}        WAIT 1")
    A(f"{indent}        SET DlWait TO DlWait + 1")
    A(f"{indent}        " + _folder_get("DlDir", "$" + Q_ + "*.crdownload" + Q_, "DlTemp"))
    A(f"{indent}        " + _folder_get("DlDir", "$" + Q_ + "*.*" + Q_, "DlNow"))
    A(f"{indent}        IF DlTemp.Count = 0 THEN")
    A(f"{indent}            IF DlNow.Count > DlCountBefore THEN")
    A(f"{indent}                SET DlDone TO True")
    A(f"{indent}            END")
    A(f"{indent}        END")
    A(f"{indent}        IF DlWait >= {timeout} THEN")
    A(f"{indent}            SET DlDone TO True")
    A(f"{indent}        END")
    A(f"{indent}    END")
    A(f"{indent}    " + _folder_get("DlDir", "$" + Q_ + "*.*" + Q_, "DlAfter"))
    A(f"{indent}    " + _folder_get("DlDir", "$" + Q_ + "FNDWRR*.txt" + Q_, "DlErrAfter"))
    _autherr = ("ステップ%d（ダウンロード）で落ちてきたのは認証エラーのファイル（FNDWRR.txt）でした。"
                "エビデンスにしていません" % step_no)
    if not save_link:
        _autherr += "。このダウンロードを「リンク先を保存」にしてください"
    A(f"{indent}    IF DlErrAfter.Count > DlErrBefore.Count THEN")
    A(f"{indent}        SET RowError TO {_robin_str(_autherr)}")
    A(f"{indent}    END")
    A(f"{indent}    IF DlAfter.Count > DlCountBefore AND DlErrAfter.Count = DlErrBefore.Count THEN")
    A(f"{indent}        # 一番新しいものが今回落ちてきたファイル")
    A(f"{indent}        " + _folder_get_sorted("DlDir", "$" + Q_ + "*.*" + Q_, "DlSorted"))
    A(f"{indent}        SET DlFile TO DlSorted[0]")
    A(f"{indent}        SET DlName TO {_robin_str(_to_robin_var(name, cols))}")
    for _ln in _name_expand(name, "DlName", indent + "        "):
        L.append(_ln)
    A(f"{indent}        # 拡張子はそのまま残るので、Excel でも PDF でも同じ書き方で足りる。")
    A(f"{indent}        # 落ちた直後はブラウザーがつかんでいることがあるので、1 秒おきに数回試す")
    L.extend(_robin_rename_retry("DlFile", "DlName", indent + "        "))
    A(f"{indent}        IF DlRnOk = False THEN")
    A(f"{indent}            SET RowError TO " + _robin_str(
        f"ステップ{step_no}（ダウンロード）で、落ちてきたファイル（%DlFile.Name%）の名前を"
        "%DlName% に変えられませんでした。同じ名前のファイルを開いていないか確かめてください"))
    if check or share or ev:
        A(f"{indent}        ELSE")
    if ev:
        A(f"{indent}            # エビデンスの列に入れる場所（画面を撮らないフロー）")
        A(f"{indent}            SET EvPath TO DlRenamed[0].FullName")
    if check:
        L.extend(_robin_check_file(check, indent + "            ", step_no))
    if share:
        # 確かめで外れた（_NG を付けた）ファイルは共有フォルダに置かない
        if check:
            A(f"{indent}            IF ChkErr = {_robin_str('')} THEN")
            L.extend(_robin_share_copy("DlRenamed", "DlRenamed[0].FullName", indent + "                "))
            A(f"{indent}            END")
        else:
            L.extend(_robin_share_copy("DlRenamed", "DlRenamed[0].FullName", indent + "            "))
    A(f"{indent}        END")
    A(f"{indent}    END")
    A(f"{indent}    IF DlAfter.Count = DlCountBefore THEN")
    _dlerr = ("ステップ%d（ダウンロード）でファイルが落ちてきませんでした"
              "（%d 秒待機）" % (step_no, timeout))
    if save_link:
        _dlerr += "。リンク先の中身が認証エラーだったときも、保存しないのでこうなります"
    A(f"{indent}        SET RowError TO {_robin_str(_dlerr)}")
    A(f"{indent}    END")
    A(f"{indent}END")
    return L


def _robin_fail(indent: str, cap_vals: str = "") -> list:
    """RowError が立っていたら、エビデンスと結果を記録して次の件へ。
    PrevFailed は件の先頭で True に置いてあるので、ここで触る必要はない。"""
    ind2 = indent + "    "
    return [
        f"{indent}IF RowError <> $'''''' THEN",
        f"{ind2}SET NgCount TO NgCount + 1",
        *_robin_shot(ind2, "FailShot"),
        f"{ind2}File.WriteText File: ResultFile "
        f"TextToWrite: $'''%RowId%,%RowKey%,失敗,\"%RowError%\",\"%FailShot%\",%RecStamp%{cap_vals}''' "
        f"AppendNewLine: True IfFileExists: File.IfFileExists.Append Encoding: File.FileEncoding.UTF8",
        f"{ind2}File.WriteText File: LogFile "
        f"TextToWrite: $'''[%RecStamp%] %RowId% / %RowKey% 失敗 %RowError%''' "
        f"AppendNewLine: True IfFileExists: File.IfFileExists.Append Encoding: File.FileEncoding.UTF8",
        # WebDriver の生の応答も残す。error と message に理由がそのまま入るので、
        # 「要素が見つかりません」だけでは分からないときの手がかりになる。
        f"{ind2}File.WriteText File: LogFile "
        f"TextToWrite: $'''[%RecStamp%] 応答 %ActResp%''' "
        f"AppendNewLine: True IfFileExists: File.IfFileExists.Append Encoding: File.FileEncoding.UTF8",
        f"{ind2}NEXT LOOP",
        f"{indent}END",
    ]


def _robin_act(cands: list, action: str, value: str, indent: str, note: str,
               step_no: int, cols: list) -> list:
    """要素操作 1 ステップ分の Robin（本文組み立て → Web サービス呼び出し → 成否判定）。"""
    cands = [_to_robin_var(c, cols) for c in _robin_filter_candidates(cands)]
    value = _to_robin_var(value, cols)
    # 注記はリテラルに入るため、単引用符を含めない形に整える
    note = _to_robin_var(note, cols).replace("'", "").replace("[", "").replace("]", "")
    body_args = _act_json(cands, action, value)
    # %JsAct% は Robin 側で展開させたいので、文字列のまま残す
    # exists は「文字列が見つからない」、click/fill は「要素が見つからない」
    why = "画面に文字列がありません" if action == "exists" else "で要素が見つかりません"
    reason = (f"ステップ{step_no}（{note}）{why}" if action == "exists"
              else f"ステップ{step_no}（{note}）{why}")
    # 待ちは「# [番号] …」の行より前に置く（読み解きで、その行と ActBody を続けて見るため）
    head = _robin_wait_idle(indent) + [
        f"{indent}# [{step_no}] {note}",
        f"{indent}SET ActBody TO $'''{{\"script\": \"%JsAct%\", \"args\": {body_args}}}'''",
    ]
    if action == "exists":
        # 完了確認は「今この画面に出ているか」を 1 回だけ見る（待つときは timeout を使う）
        call = [_web("ExecUrl", "Post", "ActBody", "ActResp", "ActStatus", indent)]
    else:
        call = _robin_act_retry(indent)
    return head + call + [
        # 応答コードを先に見る。WebDriver がエラーを返すと value の中身が
        # error/message に入れ替わり、ok が無くなる。そのまま読みに行くと
        #「プロパティがありません」という、原因の分からないエラーになる。
        f"{indent}IF ActStatus <> 200 THEN",
        f"{indent}    SET RowError TO $'''ステップ{step_no}（{note}）で WebDriver が"
        f"エラーを返しました（HTTP %ActStatus%）'''",
        f"{indent}END",
        f"{indent}IF ActStatus = 200 THEN",
        f"{indent}    Variables.ConvertJsonToCustomObject Json: ActResp CustomObject=> ActObj",
        f"{indent}    IF ActObj['value']['ok'] <> True THEN",
        f"{indent}        SET RowError TO $'''{reason}'''",
        f"{indent}    END",
        f"{indent}END",
    ]


# 生成中の設定（write_robin が決める）。idle: 画面が落ち着くまで待つ
# frame: いま書いているステップの録画の "frame"（そのフレームの中だけで目印を探す）
_GEN = {"idle": False, "frame": None, "share_cap": None}


def _frame_of(st: dict):
    """録画の "frame"（番号の並び [1, 0] か、フレームの名前）。一番上の画面なら None。"""
    f = st.get("frame")
    if isinstance(f, list) and f and all(isinstance(x, int) and not isinstance(x, bool) for x in f):
        return f
    if isinstance(f, str) and f.strip():
        return f.strip()
    return None


def _act_json(cands, action: str, value) -> str:
    """共通 JS に渡す args。録画にフレームがあれば 4 つ目に付ける。"""
    args = [cands, action, value]
    if _GEN["frame"] is not None:
        args.append(_GEN["frame"])
    return json.dumps(args, ensure_ascii=False)


def _robin_wait_idle(indent: str) -> list:
    """画面が落ち着くまで待つ（最大 StepWait 秒）。サイトの設定でオンのときだけ入る。

    「少しあとに動く予約」（setTimeout の 3 秒以内）・通信・読み込み中・押した直後が
    無くなるまで、1 秒おきに見る。実 EDI1 の年月の欄は、値が変わると 1 秒後に自動で
    送信する。その間に「検索」を押すと、あとから動いた自動送信に検索が消された。
    落ち着かないまま上限が来たら、そのまま次の操作に進む（今までと同じ動き）。"""
    if not _GEN["idle"]:
        return []
    i2 = indent + "    "
    body = json.dumps({"script": "%JsAct%", "args": [[], "idle", ""]}, ensure_ascii=False)
    return [
        f"{indent}# 画面が落ち着くまで待つ（予約・通信・読み込み中が無くなるまで。最大 StepWait 秒）",
        f"{indent}SET IdleBody TO $'''{body}'''",
        f"{indent}SET IdleOk TO False",
        f"{indent}SET IdleWaited TO 0",
        f"{indent}LOOP WHILE IdleOk = False AND IdleWaited < StepWait",
        _web("ExecUrl", "Post", "IdleBody", "IdleResp", "IdleStatus", i2),
        f"{i2}IF IdleStatus = 200 THEN",
        f"{i2}    Variables.ConvertJsonToCustomObject Json: IdleResp CustomObject=> IdleObj",
        f"{i2}    IF IdleObj['value']['ok'] = True THEN",
        f"{i2}        SET IdleOk TO True",
        f"{i2}    END",
        f"{i2}END",
        f"{i2}IF IdleOk = False THEN",
        f"{i2}    WAIT 1",
        f"{i2}    SET IdleWaited TO IdleWaited + 1",
        f"{i2}END",
        f"{indent}END",
    ]


def _robin_act_retry(indent: str) -> list:
    """要素が見つかるまで 1 秒おきに探し直す（最大 StepWait 秒）。

    クリックで画面が切り替わる途中は、次の要素がまだ無い。1 回だけ探すと、
    読み込みに 2〜3 秒かかるサイトで「要素が見つかりません」になる。
    見つかったときに 1 回だけ操作するので、二重に押すことはない。
    切り替わり中は WebDriver がエラー応答を返すこともあるので、それも探し直す。"""
    i2 = indent + "    "
    return [
        f"{indent}SET ActFound TO False",
        f"{indent}SET ActWaited TO 0",
        f"{indent}LOOP WHILE ActFound = False AND ActWaited < StepWait",
        _web("ExecUrl", "Post", "ActBody", "ActResp", "ActStatus", i2),
        f"{i2}IF ActStatus = 200 THEN",
        f"{i2}    Variables.ConvertJsonToCustomObject Json: ActResp CustomObject=> ActObj",
        f"{i2}    IF ActObj['value']['ok'] = True THEN",
        f"{i2}        SET ActFound TO True",
        f"{i2}    END",
        f"{i2}END",
        f"{i2}IF ActFound = False THEN",
        f"{i2}    WAIT 1",
        f"{i2}    SET ActWaited TO ActWaited + 1",
        f"{i2}END",
        f"{indent}END",
    ]


# キーの操作（press）。WebDriver の「操作の並び」（/actions）で、本物のキー入力として送る。
# 画面の中で作った偽のキー入力（JavaScript の KeyboardEvent）は、Salesforce の検索窓などが
# 受け付けないことがあるため。値は W3C の決まりのキー番号（Enter は U+E007）
PRESS_KEYS = {"Enter": "\\\\uE007", "Tab": "\\\\uE004", "Escape": "\\\\uE00C"}


def _robin_press(st: dict, indent: str, step_no: int, cols: list) -> list:
    """キーを押す。目印があれば先にその要素へフォーカスを合わせてから送る。

    キー操作はフォーカスのある要素に届く。入力のあとフォーカスを外す設定や、
    JavaScript の click() ではフォーカスが移らないため、明示的に focus() する。"""
    key = str(st.get("key", "Enter"))
    code = PRESS_KEYS.get(key, PRESS_KEYS["Enter"])
    cands = _candidates(st)
    out = [f"{indent}# {key} キーを押す（キーボードの操作として送る）"]
    if cands:
        out += _robin_act(cands, "focus", "", indent, f"press {cands[0]}", step_no, cols)
        out += [f"{indent}IF RowError = {_robin_str('')} THEN"]
        body_ind = indent + "    "
    else:
        body_ind = indent
    body = ('{"actions": [{"type": "key", "id": "kb", "actions": '
            '[{"type": "keyDown", "value": "' + code + '"}, {"type": "keyUp", "value": "' + code + '"}]}]}')
    out += [f"{body_ind}SET KeyBody TO $'''{body}'''",
            _web("ActionsUrl", "Post", "KeyBody", "KeyResp", "KeyStatus", body_ind),
            f"{body_ind}IF KeyStatus <> 200 THEN",
            f"{body_ind}    SET RowError TO $'''ステップ{step_no}（{key} キー）で WebDriver が"
            "エラーを返しました（HTTP %KeyStatus%）'''",
            f"{body_ind}END"]
    if cands:
        out.append(f"{indent}END")
    return out


def _robin_type_keys(st: dict, indent: str, step_no: int, cols: list) -> list:
    """値をキー入力として 1 文字ずつ打ち込む（change の typeKeys）。

    JavaScript で value を入れても、画面の部品（Salesforce の全体検索など）が
    受け付けないことがある。共通 JS で入力欄にフォーカスを合わせて中身を選び、
    打ち込むキーの並びを作らせて、それを WebDriver の /actions で送る。"""
    cands = _candidates(st)
    value = st.get("value", "")
    i2 = indent + "    "
    out = [f"{indent}# 値をキー入力として打ち込む（画面が JavaScript で入れた値を受け付けないため）"]
    out += _robin_act(cands, "typeKeys", value, indent, f"type {cands[0] if cands else ''}", step_no, cols)
    out += [f"{indent}IF RowError = {_robin_str('')} THEN",
            f"{i2}SET KeyBody TO ActObj['value']['text']",
            _web("ActionsUrl", "Post", "KeyBody", "KeyResp", "KeyStatus", i2),
            f"{i2}IF KeyStatus <> 200 THEN",
            f"{i2}    SET RowError TO $'''ステップ{step_no}（キー入力）で WebDriver が"
            "エラーを返しました（HTTP %KeyStatus%）'''",
            f"{i2}END",
            f"{indent}END"]
    return out


def _xframe_of(st: dict):
    """別のサイトの埋め込み画面（Box など）の中の操作なら、録画のフレーム番号の並び。

    録画で target が "main" 以外（埋め込み画面の URL）になっているステップに、
    変換器が crossFrame を付ける。別のサイトの画面は、ページの外の JavaScript からは
    読めない（ブラウザーの決まり）ので、WebDriver で画面の中へ切り替えてから操作する。"""
    f = st.get("frame")
    if st.get("crossFrame") and isinstance(f, list) and f and \
            all(isinstance(x, int) and not isinstance(x, bool) for x in f):
        return f
    return None


def _robin_frame_top(indent: str, host: str = "") -> list:
    """埋め込み画面から、いちばん外の画面へ戻る。

    サイト名で開き直した画面（host あり）は、ブラウザーの「戻る」で元の画面へ戻る。"""
    if host:
        return [f"{indent}# 埋め込み画面から元の画面へ戻る",
                f"{indent}# （{host} の画面を開き直していたので、ブラウザーの「戻る」で戻る）",
                f"{indent}SET BackBody TO $'''{{}}'''",
                _web("BackUrl", "Post", "BackBody", "BackResp", "BackStatus", indent)]
    return [f"{indent}# 埋め込み画面から元の画面へ戻る",
            f"{indent}SET FrameBody TO $'''{{\"id\": null}}'''",
            _web("FrameUrl", "Post", "FrameBody", "FrameResp", "FrameStatus", indent)]


def _next_opens_host(steps: list, i: int) -> bool:
    """i 番目の次の手順（コメントを除く）が、サイト名で開き直す埋め込み画面の中の手順か。"""
    for nx in steps[i + 1:]:
        if nx.get("type") == "comment":
            continue
        return bool(_xframe_of(nx) and _frame_host(nx))
    return False


def _robin_snapshot_frames(indent: str) -> list:
    """次の手順で開く埋め込み画面を見分けるため、今ある埋め込み画面（CDP の Target.getTargets）を控える。

    Salesforce は前に開いたレコードのタブを裏に残すので、前の件の Box の画面も残っている。
    控えておいた画面を除けば、この件で新しく開いた Box の画面だけが残る。"""
    i2 = indent + "    "
    return [f"{indent}# 次の手順で開く埋め込み画面を見分けるため、今ある埋め込み画面を控えておく",
            f"{indent}SET CdpTgtBody TO $'''{{\"cmd\": \"Target.getTargets\", \"params\": {{}}}}'''",
            _web("CdpUrl", "Post", "CdpTgtBody", "CdpTgtBefore", "CdpTgtBeforeStatus", indent),
            f"{indent}IF CdpTgtBeforeStatus <> 200 THEN",
            f"{i2}SET CdpTgtBefore TO $'''null'''",
            f"{indent}END"]


def _robin_leave_host_page(host: str, indent: str) -> list:
    """前の件が、開き直した埋め込み画面（host）の中で止まっていたら、元の画面へ戻る。"""
    i2, i3 = indent + "    ", indent + "        "
    return [f"{indent}# 前の件が {host} の画面で止まっていたら、ブラウザーの「戻る」で元の画面へ戻る",
            f"{indent}SET HrefBody TO $'''{{\"script\": \"return location.href.indexOf(arguments[0]) >= 0;\", "
            f"\"args\": [\"{host}\"]}}'''",
            _web("ExecUrl", "Post", "HrefBody", "HrefResp", "HrefStatus", indent),
            f"{indent}IF HrefStatus = 200 THEN",
            f"{i2}Variables.ConvertJsonToCustomObject Json: HrefResp CustomObject=> HrefObj",
            f"{i2}IF HrefObj['value'] = True THEN",
            f"{i3}SET BackBody TO $'''{{}}'''",
            _web("BackUrl", "Post", "BackBody", "BackResp", "BackStatus", i3),
            f"{i2}END",
            f"{indent}END"]


# 埋め込み画面（iframe）のうち、読み込んだ先のアドレスにサイト名を含むものを探して、そのアドレスを返す。
# 部品の中（shadow DOM）と、同じサイトの埋め込み画面の中も探し、見えているものを優先する。
# Salesforce の「資料」タブの Box は、Salesforce の埋め込み画面の中にさらに埋め込まれていて、
# WebDriver では中へ切り替えられない（応答 404）。そこで Box のアドレスを取り出して、その画面を開き直す。
# Robin のリテラルと JSON の文字列に入れるので、引用符とバックスラッシュは使わない。
FRAME_FIND_JS = (
    "var h = arguments[0], vis = [], hid = []; "
    "function walk(r) { var fs = r.querySelectorAll(`iframe, frame`); "
    "for (var i = 0; i < fs.length; i++) { var f = fs[i]; "
    "if (f.getClientRects().length > 0) { vis.push(f); } else { hid.push(f); } "
    "var d = null; try { d = f.contentDocument; } catch (e) { d = null; } "
    "if (d && d.documentElement) { walk(d); } } "
    "var es = r.querySelectorAll(`*`); "
    "for (var j = 0; j < es.length; j++) { if (es[j].shadowRoot) { walk(es[j].shadowRoot); } } } "
    "walk(document); "
    "var cdp = arguments[1], th = [], hits = [], old = [], bf = arguments[2]; "
    "if (bf && bf.value && bf.value.targetInfos) { for (var b = 0; b < bf.value.targetInfos.length; b++) { "
    "old.push(bf.value.targetInfos[b].targetId); } } "
    "if (cdp && cdp.value && cdp.value.targetInfos) { var ti = cdp.value.targetInfos; "
    "for (var t = 0; t < ti.length; t++) { if (ti[t].type !== `iframe` || old.indexOf(ti[t].targetId) >= 0) { continue; } "
    "var tu = String(ti[t].url || ``), thn = ``; try { thn = new URL(tu).hostname; } catch (e) { thn = ``; } "
    "if (thn && th.indexOf(thn) < 0) { th.push(thn); } "
    "if (tu.indexOf(`http`) === 0 && tu.indexOf(h) >= 0) { hits.push(tu); } } "
    "var pp = location.pathname.split(`/`), ri = pp.indexOf(`r`), rid = ri >= 0 ? (pp[ri + 2] || ``) : ``; "
    "var mine = []; for (var m = 0; m < hits.length; m++) { if (rid && hits[m].indexOf(rid) >= 0) { mine.push(hits[m]); } } "
    "if (hits.length === 1) { return { ok: true, url: hits[0], n: ti.length, hosts: th.join(` `) }; } "
    "if (mine.length === 1) { return { ok: true, url: mine[0], n: ti.length, hosts: th.join(` `) }; } "
    "if (hits.length > 1) { return { ok: false, n: ti.length, hosts: h + ` の画面が ` + hits.length + ` 個あり、どれか決められません` }; } } "
    "var list = vis.concat(hid), hs = []; "
    "for (var q = 0; q < list.length; q++) { var hn = ``; "
    "try { hn = new URL(list[q].src, location.href).hostname; } catch (e) { hn = ``; } "
    "if (hn && hs.indexOf(hn) < 0) { hs.push(hn); } } "
    "var res = { ok: false, n: list.length, hosts: hs.join(` `) + (th.length ? ` / iframe: ` + th.join(` `) : ``) }; "
    "for (var p = 0; p < list.length; p++) { var u = String(list[p].src || ``); "
    "if (u.indexOf(`http`) === 0 && u.indexOf(h) >= 0) { res.ok = true; res.url = u; return res; } } "
    "return res;")


def _frame_host(st: dict) -> str:
    """埋め込み画面のサイト名。Robin と JSON にそのまま入れるので、使える文字だけ残す。"""
    return "".join(ch for ch in str(st.get("frameHost") or "") if ch.isascii() and (ch.isalnum() or ch in ".-"))


def _robin_frame_in(path: list, indent: str, host: str = "") -> list:
    """埋め込み画面（別のサイト）の中へ切り替える。遅れて出るので、切り替えられるまで待つ（最大 StepWait 秒）。

    サイト名（host）があれば、src にその名前を含む iframe を探して切り替える。
    Salesforce は前に開いた画面の iframe も残すので、番号だと別の画面に入ることがある。"""
    i2, i3 = indent + "    ", indent + "        "
    mark = f"# 埋め込み画面（別のサイト）の中へ切り替える frame={json.dumps(path)}" + (f" host={host}" if host else "")
    out = [f"{indent}{mark}",
           f"{indent}SET FrameOk TO False",
           f"{indent}SET FrameWaited TO 0",
           f"{indent}LOOP WHILE FrameOk = False AND FrameWaited < StepWait",
           f"{i2}SET FrameBody TO $'''{{\"id\": null}}'''",
           _web("FrameUrl", "Post", "FrameBody", "FrameResp", "FrameStatus", i2)]
    if host:
        return _robin_frame_in_host(path, indent, host)
    for n, idx in enumerate(path):
        cond = "" if n == 0 else f"{i2}IF FrameStatus = 200 THEN"
        ind = i2 if n == 0 else i3
        if cond:
            out.append(cond)
        out += [f"{ind}SET FrameBody TO $'''{{\"id\": {int(idx)}}}'''",
                _web("FrameUrl", "Post", "FrameBody", "FrameResp", "FrameStatus", ind)]
        if cond:
            out.append(f"{i2}END")
    out += [f"{i2}IF FrameStatus = 200 THEN",
            f"{i2}    SET FrameOk TO True",
            f"{i2}ELSE",
            f"{i2}    WAIT 1",
            f"{i2}    SET FrameWaited TO FrameWaited + 1",
            f"{i2}END",
            f"{indent}END"]
    return out


def _robin_frame_in_host(path: list, indent: str, host: str) -> list:
    """サイト名で埋め込み画面を探し、そのアドレスで開き直す（最大 StepWait 秒）。

    Salesforce の部品の中や、Salesforce の埋め込み画面の中にある iframe へは、WebDriver で
    切り替えられない（応答 404）。そこで、埋め込み画面のアドレス（src）を JavaScript で取り出し、
    同じタブでその画面を開く。読み取りが終わったら、ブラウザーの「戻る」で元の画面へ戻る。
    アドレスはログに書かない（Box のアドレスにはログイン用の文字が入っていることがある）。"""
    i2, i3, i4 = indent + "    ", indent + "        ", indent + "            "
    return [
        f"{indent}# 埋め込み画面（別のサイト）の中へ切り替える frame={json.dumps(path)} host={host}",
        f"{indent}# （{host} の埋め込み画面のアドレスを取り出して、その画面を開き直す）",
        f"{indent}SET FrameOk TO False",
        f"{indent}SET FrameWaited TO 0",
        f"{indent}SET FrameHosts TO $''''''",
        f"{indent}SET FrameStatus TO 0",
        f"{indent}LOOP WHILE FrameOk = False AND FrameWaited < StepWait",
        f"{i2}# 別のサイトの埋め込み画面（Box）のアドレスは、ブラウザーの管理情報（CDP の Target.getTargets）から取る",
        f"{i2}SET CdpTgtBody TO $'''{{\"cmd\": \"Target.getTargets\", \"params\": {{}}}}'''",
        _web("CdpUrl", "Post", "CdpTgtBody", "CdpTgtResp", "CdpTgtStatus", i2),
        f"{i2}IF CdpTgtStatus <> 200 THEN",
        f"{i3}SET CdpTgtResp TO $'''null'''",
        f"{i2}END",
        f"{i2}SET FindBody TO $'''{{\"script\": \"%FrameFindJs%\", \"args\": [\"{host}\", %CdpTgtResp%, %CdpTgtBefore%]}}'''",
        _web("ExecUrl", "Post", "FindBody", "FindResp", "FindStatus", i2),
        f"{i2}IF FindStatus = 200 THEN",
        f"{i3}Variables.ConvertJsonToCustomObject Json: FindResp CustomObject=> FindObj",
        f"{i3}SET FrameHosts TO FindObj['value']['hosts']",
        f"{i3}IF FindObj['value']['ok'] = True THEN",
        f"{i4}SET FrameSrc TO FindObj['value']['url']",
        f"{i4}SET FrameGo TO $'''{{\"url\": \"%FrameSrc%\"}}'''",
        _web("GoUrl", "Post", "FrameGo", "FrameResp", "FrameStatus", i4),
        f"{i4}IF FrameStatus = 200 THEN",
        f"{i4}    SET FrameOk TO True",
        f"{i4}END",
        f"{i3}END",
        f"{i2}END",
        f"{i2}IF FrameOk = False THEN",
        f"{i3}WAIT 1",
        f"{i3}SET FrameWaited TO FrameWaited + 1",
        f"{i2}END",
        f"{indent}END",
        f"{indent}IF FrameOk = False THEN",
        f"{i2}SET RowError TO $'''埋め込み画面（{host}）を開けませんでした"
        "（この画面の埋め込み画面: %FrameHosts%／応答 %FindStatus% %FrameStatus%）'''",
        f"{indent}END",
    ] + _robin_host_signin(host, indent)


def _robin_host_signin(host: str, indent: str) -> list:
    """開き直した画面がサインイン画面なら、人にサインインしてもらってから開き直す。

    「資料」タブの中の Box は Salesforce から渡される情報で見えるが、単独で開くと、
    ブラウザーが Box にサインインしていない PC ではサインイン画面になる（PAD のブラウザーは
    毎回まっさら）。パスワードは人が入れる。サインインが要るのは最初の 1 件だけ。"""
    i2, i3, i4, i5 = (indent + "    " * k for k in range(1, 5))
    chk = ("SET LoginBody TO $'''{\"script\": \"return location.href.indexOf(arguments[0]) >= 0;\", "
           "\"args\": [\"/login\"]}'''")
    msg = (f"このブラウザーで {host} にサインインしていません。\n\n"
           "PAD が開いたブラウザーに出ているサインイン画面で、「安全なサインイン」などから"
           "サインインしてください。\nフォルダが表示されたら［OK］を押してください（続きを流します）。")
    return [
        f"{indent}# {host} のサインイン画面になっていたら、人にサインインしてもらう（最初の 1 件だけ）",
        f"{indent}IF FrameOk = True THEN",
        f"{i2}WAIT 2",
        i2 + chk,
        _web("ExecUrl", "Post", "LoginBody", "LoginResp", "LoginStatus", i2),
        f"{i2}IF LoginStatus = 200 THEN",
        f"{i3}Variables.ConvertJsonToCustomObject Json: LoginResp CustomObject=> LoginObj",
        f"{i3}IF LoginObj['value'] = True THEN",
        f"{i4}Display.ShowMessageDialog.ShowMessage Title: {_robin_str(host + ' へのサインイン')} Message: "
        + _robin_str(msg) + " Icon: Display.Icon.Information Buttons: Display.Buttons.OK "
        "DefaultButton: Display.DefaultButton.Button1 IsTopMost: True ButtonPressed=> LoginBtn",
        f"{i4}# サインインのあと、同じ画面をもう一度開く",
        _web("GoUrl", "Post", "FrameGo", "FrameResp", "FrameStatus", i4),
        f"{i4}WAIT 2",
        _web("ExecUrl", "Post", "LoginBody", "LoginResp", "LoginStatus", i4),
        f"{i4}IF LoginStatus = 200 THEN",
        f"{i5}Variables.ConvertJsonToCustomObject Json: LoginResp CustomObject=> LoginObj",
        f"{i5}IF LoginObj['value'] = True THEN",
        f"{i5}    SET RowError TO {_robin_str(host + ' にサインインしていません（サインイン画面のままでした）')}",
        f"{i5}END",
        f"{i4}END",
        f"{i3}END",
        f"{i2}END",
        f"{indent}END",
    ]


def _robin_act_best_effort(cands: list, action: str, value: str, indent: str,
                           note: str, cols: list) -> list:
    """復帰処理や後片付け用。成否を判定せず、通るところまで進める。"""
    cands = [_to_robin_var(c, cols) for c in _robin_filter_candidates(cands)]
    value = _to_robin_var(value, cols)
    note = _to_robin_var(note, cols).replace("'", "").replace("[", "").replace("]", "")
    body_args = _act_json(cands, action, value)
    return [
        f"{indent}# {note}",
        f"{indent}SET ActBody TO $'''{{\"script\": \"%JsAct%\", \"args\": {body_args}}}'''",
        _web("ExecUrl", "Post", "ActBody", "ActResp", "ActStatus", indent),
        f"{indent}WAIT 1",
    ]


def _prescan_cols(steps: list, cols: list) -> None:
    """{{列名}} の参照を先に全部拾って cols を確定させる。

    結果 CSV のヘッダーを書く時点で列名が分かっていないと、業務キーの列名が
    プレースホルダのまま出力されてしまうため、emit の前に 1 周する。
    登録順は emit 時と同じなので Col 番号はずれない。"""
    for st in steps:
        for sel in _candidates(st):
            _to_robin_var(sel, cols)
        for key in ("value", "text", "name", "url"):
            v = st.get(key)
            if v is not None:
                _to_robin_var(v, cols)


def _lint_robin(lines: list, log=print) -> list:
    """生成した Robin を貼り付ける前に、実機で判明している落とし穴を機械的に洗う。

    PAD は解釈できない行をエラーも出さずに無視するため、生成時に気づけないと
    「貼り付けたのに一部のアクションが無い」という形で後から発覚する。
    検出するもの:
      * 長すぎる 1 行（黙って無視される）
      * `SET x TO %y%` — 変数を変数に代入するとき % で囲んではいけない
      * Web サービス呼び出しに EncodeRequestBody: False が無い
      * $'''…''' の中のエスケープされていない単引用符
      * 実機で貼り付けを確認していない列挙値（Display.Icon.Error で貼り付けが落ちた）
    """
    # 実機で貼り付けを確認済みの列挙値だけを許す。PAD は解釈できない値の行を
    # 黙って捨てるため、UI に選択肢があっても Robin の綴りが同じとは限らない。
    known_enums = {
        "Display.Icon": {"None", "Information", "Warning", "Question"},
        "Display.Buttons": {"OK", "OKCancel", "YesNo", "YesNoCancel"},
        "Display.DefaultButton": {"Button1", "Button2", "Button3"},
        "Web.Method": {"Get", "Post", "Delete"},
        "File.IfFileExists": {"Append", "Overwrite"},
        "File.FileEncoding": {"UTF8", "Unicode"},
        "File.IfExists": {"DoNothing", "Overwrite"},
    }
    warns = []
    for i, ln in enumerate(lines, 1):
        s = ln.strip()
        # 未解決のプレースホルダはコメント行に残っていても不可。
        # 列名やSECRETの変換漏れをここで捕まえる。閉じかっこ側は見ない
        # （WebDriver の JSON 本文が正当に }}} で終わるため）。
        if "{{" in s:
            warns.append(f"{i}行: 未解決のプレースホルダが残っています: {s[:80]}")
        if s.startswith("#"):
            continue
        if len(ln) > 700:
            warns.append(f"{i}行: 1行が長すぎます（{len(ln)}文字）。分割してください")
        m = re.match(r"^SET\s+\w+\s+TO\s+%(\w+)%\s*$", s)
        if m:
            warns.append(
                f"{i}行: SET の右辺で % を使っています。"
                f"変数の代入は `TO {m.group(1)}` と裸で書きます: {s}")
        if "InvokeWebService" in s and "EncodeRequestBody: False" not in s:
            warns.append(f"{i}行: EncodeRequestBody: False がありません（本文がURLエンコードされます）")
        for ns, ok in known_enums.items():
            for val in re.findall(re.escape(ns) + r"\.(\w+)", s):
                if val not in ok:
                    warns.append(
                        f"{i}行: {ns}.{val} は実機で未確認の列挙値です。"
                        f"確認済み: {'/'.join(sorted(ok))}")
        for lit in re.findall(r"\$'''(.*?)'''", s):
            # %''% は PAD の「空の文字」の式（実機の Robin がこの形）なので除く
            body = lit.replace("\\'", "").replace("%''%", "")
            if "'" in body:
                warns.append(f"{i}行: リテラル内の単引用符が未エスケープです（\\' にする）: {s[:80]}")
        # JSON 本文に生の二重引用符が混ざっていないか。
        # {"script": "…", "args": […]} の中で " が閉じてしまうと、WebDriver は
        # 「invalid argument: missing command parameters」を返す。
        # 例: aria/検収照会[role="link"] のようなセレクタをそのまま埋めた場合。
        key = 'args\\": ['
        if key in s:
            args_part = s.split(key, 1)[1]
            if '"' in args_part.replace('\\"', ""):
                warns.append(
                    f"{i}行: JSON 本文の args に生の二重引用符が入っています。"
                    f"そのままだと WebDriver がエラーを返します: {s[:80]}")
    for w in warns:
        log(f"  ⚠ {w}")
    return warns


Q_ = "'''"   # Robin のリテラル区切り

# ------------------------------------------------------------
# バッチ定義の埋め込み（Robin から元のバッチ定義を取り出せるようにする）
#
# Robin の末尾に、複数行コメント /# … #/ として入れる。PAD ではコメント 1 個に
# まとまり、PAD でコピーして戻しても中身は変わらない（2026/11/15 実機で確認）。
# 中身は JSON を UTF-8 → Base64 にしたもの。PAD はコメント内の \ を \\ に
# 書き換えるが、Base64 は英数字と + / = だけなので影響を受けない。
# 圧縮しないのは、Python 版とブラウザ版で出力を必ず一致させるため。
# ------------------------------------------------------------
PADBATCH_TAG = "PADBATCH v1"
PADBATCH_END = "PADBATCH END"
PADBATCH_WIDTH = 100


def _canon_json(o):
    """ブラウザ版と同じ JSON になるよう、整数値の小数（1.0）を整数にそろえる。"""
    if isinstance(o, dict):
        return {k: _canon_json(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_canon_json(v) for v in o]
    if isinstance(o, float) and o.is_integer():
        return int(o)
    return o


def batch_embed_lines(batch: dict) -> list:
    """Robin の末尾に付ける、バッチ定義の埋め込み（複数行コメント）。"""
    mini = json.dumps(_canon_json(batch), ensure_ascii=False, separators=(",", ":"))
    data = mini.encode("utf-8")
    b64 = base64.b64encode(data).decode("ascii")
    chunks = [b64[i:i + PADBATCH_WIDTH] for i in range(0, len(b64), PADBATCH_WIDTH)]
    crc = f"{zlib.crc32(data) & 0xFFFFFFFF:08x}"
    return [
        "",
        "# ---------- 元のバッチ定義（変換器にこの Robin を読み込ませると取り出せる）----------",
        "# PAD はコメントとして読み飛ばす。中身は書き換えないこと。",
        "/#",
        f"{PADBATCH_TAG} lines={len(chunks)} bytes={len(data)} crc32={crc}",
        *chunks,
        PADBATCH_END,
        "#/",
    ]


def extract_batch_from_robin(text: str):
    """Robin に埋め込んだバッチ定義を取り出す。戻り値は (batch, 理由)。

    埋め込みが無いとき・壊れているときは batch が None で、理由に説明が入る。
    PAD でコピーし直した Robin（行末の空白・改行 CRLF）でも読めるようにする。"""
    lines = [ln.strip() for ln in text.replace("\r\n", "\n").split("\n")]
    try:
        start = next(i for i, ln in enumerate(lines) if ln.startswith(PADBATCH_TAG))
    except StopIteration:
        return None, "バッチ定義が埋め込まれていません"
    head = dict(kv.split("=", 1) for kv in lines[start][len(PADBATCH_TAG):].split() if "=" in kv)
    body = []
    for ln in lines[start + 1:]:
        if ln == PADBATCH_END:
            break
        body.append(ln)
    else:
        return None, "埋め込みの終わり（PADBATCH END）が見つかりません"
    if head.get("lines") and str(len(body)) != head["lines"]:
        return None, f"埋め込みの行数が合いません（{len(body)} / {head['lines']} 行）"
    try:
        data = base64.b64decode("".join(body), validate=True)
    except (ValueError, TypeError):
        return None, "埋め込みの中身が壊れています（Base64 として読めません）"
    if head.get("crc32") and f"{zlib.crc32(data) & 0xFFFFFFFF:08x}" != head["crc32"]:
        return None, "埋め込みの中身が壊れています（検査値が合いません）"
    try:
        return json.loads(data.decode("utf-8")), ""
    except (ValueError, UnicodeDecodeError):
        return None, "埋め込みの中身が壊れています（JSON として読めません）"


# ------------------------------------------------------------
# Robin を読み解いてバッチ定義に組み立て直す（埋め込みの無い古い Robin 用）
#
# この変換器が書いた Robin は形が決まっているので、ステップの目印・操作・値を
# 読み取れる。ただし変換のときに形が変わったもの（ダブルクリック、setup の入力、
# コメントの {{SECRET}} など）は戻せない。戻せなかったものは notes に残す。
# 確かめ方: バッチ定義 → Robin → 読み解き → Robin が、元の Robin と同じになること。
# ------------------------------------------------------------
_RX_ACT = re.compile(r"^SET ActBody TO \$'''(.*)'''$")
_RX_COL = re.compile(r"^SET Col(\d+) TO Row\['(.*)'\]$")
_RX_SET_STR = re.compile(r"^SET (\w+) TO \$'''(.*)'''$")
_RX_SET_NUM = re.compile(r"^SET (\w+) TO (\d+)$")
_RX_HINT = re.compile(r"「([^」]+)」が見える画面")
_DEFAULT_SHOT = "@ID@__@KEY@__@STAMP@"
_Q3 = "'" * 3


def _robin_unstr(v: str) -> str:
    """Robin の文字列リテラルの中身を元の文字列に戻す（\\\\ → \\、\\' → '）。"""
    out, i = [], 0
    while i < len(v):
        if v[i] == "\\" and i + 1 < len(v) and v[i + 1] in "\\'":
            out.append(v[i + 1])
            i += 2
        else:
            out.append(v[i])
            i += 1
    return "".join(out)


def _act_args(line: str):
    """SET ActBody の行から args（[候補, 操作, 値]）を取り出す。読めなければ None。"""
    m = _RX_ACT.match(line)
    if not m:
        return None
    for raw in (m.group(1), _robin_unstr(m.group(1))):
        try:
            args = json.loads(raw).get("args")
        except (ValueError, AttributeError):
            continue
        if isinstance(args, list) and len(args) >= 3 and isinstance(args[0], list):
            return args
    return None


_RX_NOTE = re.compile(r"^# (?:\[\d+\] |復帰: |後処理: )?(?:click|fill) (.+)$")


def _first_from_note(cands: list, note: str) -> list:
    """ActBody の候補は ID が先に並び替わっている。直前のコメントには録画の
    1 番目の候補が残っているので、それを先頭に戻す。"""
    m = _RX_NOTE.match(note)
    if not m:
        return cands
    head = m.group(1)
    if head not in cands and _robin_filter_candidates([head]) == [head]:
        # 変換で落とされる候補ではないのに無い → PAD で候補が直され、コメントが
        # 古いまま。コメントの候補は足さない（直した内容を戻してしまうため）
        return cands
    return [head] + [c for c in cands if c != head]


def pad_copy_normalize(text: str) -> str:
    """PAD のデザイナーからコピーした Robin を、変換器が書いた形に戻す。

    PAD はコピーするとき、文字列 $'''…''' の中の「"」を「\\"」と書き出す（実機で確かめた）。
    そのままでは ActBody の JSON が読めず、操作が 1〜2 個しか戻らなかった。
    変換器は文字列の中に「\\"」を書かない（「\\」は「\\\\」と書く）ので、「\\\\」以外の「\\"」を「"」に戻す。"""
    return re.sub(r'(?<!\\)((?:\\\\)*)\\"', r'\1"', str(text))


def parse_robin(text: str):
    """Robin を読み解いてバッチ定義を組み立てる。戻り値は (batch, notes)。

    読み解けないときは batch が None。notes は「戻せなかったもの」などの説明。"""
    text = pad_copy_normalize(text)
    lines = [ln.strip() for ln in str(text).replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    if not any(_RX_ACT.match(ln) for ln in lines):
        return None, ["この変換器で作った Robin ではないようです（操作の行が見つかりません）"]
    notes = []

    cols, sets = {}, {}
    retry = False
    for ln in lines:
        m = _RX_COL.match(ln)
        if m:
            cols.setdefault(int(m.group(1)), m.group(2))
            continue
        # 再実行モードの読み込み元・出力先は、普段の設定ではないので読まない
        if ln == "IF RetryMode THEN":
            retry = True
        elif retry and ln == "END":
            retry = False
        if retry:
            continue
        m = _RX_SET_STR.match(ln) or _RX_SET_NUM.match(ln)
        if m and m.group(1) not in sets:
            sets[m.group(1)] = m.group(2)

    def unvar(v):
        return re.sub(r"%Col(\d+)%",
                      lambda m: "{{" + cols[int(m.group(1))] + "}}"
                      if int(m.group(1)) in cols else m.group(0), str(v))

    def sels(cands):
        return [[unvar(c)] for c in cands]

    def framed(st, a):
        """ActBody の 4 つ目（録画のフレーム）があれば、ステップに戻す。"""
        if a is not None and len(a) > 3 and a[3] not in (None, "", []):
            st["frame"] = a[3]
        return st

    def act_at(i):
        """i 行目の操作。目印の候補は直前のコメントで録画の並びに戻す。"""
        a = _act_args(lines[i])
        if a and a[1] in ("click", "fill", "focus", "typeKeys") and i > 0:
            a = [_first_from_note(a[0], lines[i - 1])] + a[1:]
        return a

    def find(pred, start=0):
        for i in range(max(start, 0), len(lines)):
            if pred(lines[i]):
                return i
        return -1

    def section(a0, a1):
        """recover / teardown の、壊れても止めない操作を読む。"""
        out = []
        for i in range(a0, a1):
            ln = lines[i]
            if ln.startswith("# 💬 "):
                out.append({"type": "comment", "text": unvar(ln[len("# 💬 "):])})
                continue
            a = act_at(i)
            if a and a[1] == "fill":
                out.append(framed({"type": "change", "value": unvar(a[2]), "selectors": sels(a[0])}, a))
            elif a and a[1] == "click":
                out.append(framed({"type": "click", "selectors": sels(a[0])}, a))
        return out

    batch = {}
    for ln in lines[:40]:
        if ln.startswith("# タイトル:"):
            title = ln[len("# タイトル:"):].strip()
            if title:
                batch["title"] = title
            break

    opts = {}
    if 1 in cols:
        opts["idCol"] = cols[1]
    if sets.get("Browser") in ("edge", "chrome"):
        opts["browser"] = sets["Browser"]
    shot = _robin_unstr(sets.get("ShotNameFmt", _DEFAULT_SHOT))
    # 冒頭では {{列名}} を @列名@ にして書いているので戻す（@ID@ / @KEY@ / @STAMP@ はそのまま）
    for _c in cols.values():
        if _c not in ("ID", "KEY", "STAMP"):
            shot = shot.replace("@" + _c + "@", "{{" + _c + "}}")
    if shot and shot != _DEFAULT_SHOT:
        opts["shotName"] = shot
    # 共有フォルダ（置き場所 ShareRoot は PC の設定なので戻さない）
    if "ShareFmt" in sets:
        _sf = _robin_unstr(sets["ShareFmt"])
        for _c in cols.values():
            if _c not in ("ID", "KEY", "STAMP"):
                _sf = _sf.replace("@" + _c + "@", "{{" + _c + "}}")
        opts["shareFolder"] = _sf
        opts["shareShots"] = any(ln.startswith("File.Copy Files: ShotPath Destination: ShareDir")
                                 for ln in lines)
        opts["shareDownloads"] = any(ln.startswith("File.Copy Files: DlRenamed Destination: ShareDir")
                                     for ln in lines)
        if any(ln.startswith("Display.ShowMessageDialog.ShowMessageWithTimeout Title: $\'\'\'共有フォルダの確認")
               for ln in lines):
            opts["shareCheck"] = True
        if sets.get("ShareWaitSec", "").isdigit() and int(sets["ShareWaitSec"]) != SHARE_WAIT_DEFAULT:
            opts["shareWait"] = int(sets["ShareWaitSec"])
        if sets.get("ShareTries", "").isdigit() and int(sets["ShareTries"]) != SHARE_TRIES_DEFAULT:
            opts["shareTries"] = int(sets["ShareTries"])
    # 読み取った値を明細にも書き込む
    if "# ================= 読み取った値を明細に書き込む準備 =================" in lines:
        opts["writeBack"] = True
        if "# 値が入っている欄も上書きする（前の値は結果の理由に残す）" in lines:
            opts["writeBackOverwrite"] = True
    _df = _robin_unstr(sets.get("DetailsFile", ""))
    # 前のフローの結果を明細にする（以前の Robin は pad_result.csv を読むことで見分ける）
    _from_res = "SET FromResult TO True" in lines or _df.endswith("\\pad_result.csv")
    if _from_res:
        opts["detailsFromResult"] = True
        if _df.startswith("%BaseDir%\\") and _csv_name(_df[len("%BaseDir%\\"):]) not in ("", RESULT_DEFAULT):
            opts["sourceResult"] = _csv_name(_df[len("%BaseDir%\\"):])
    else:
        # BaseDir の下の明細は名前だけを残す（バッチ定義に PC のパスを入れない）
        _df = _robin_unstr(sets.get("DetailsFile", ""))
        if _df.startswith("%BaseDir%\\") and base_rel(_df[len("%BaseDir%\\"):]):
            opts["detailsName"] = base_rel(_df[len("%BaseDir%\\"):])
    _rf = _robin_unstr(sets.get("ResultFile", ""))
    if _rf.startswith("%BaseDir%\\"):
        _rn = _csv_name(_rf[len("%BaseDir%\\"):])
        if _rn and _rn != (RESULT_DEFAULT_2 if _from_res else RESULT_DEFAULT):
            opts["resultName"] = _rn
    if sets.get("CarryCols"):
        opts["carryCols"] = _robin_unstr(sets["CarryCols"])
    _bd = _robin_unstr(sets.get("BaseDir", "")).rstrip("\\")
    _dd = _robin_unstr(sets.get("DlDir", "")).rstrip("\\")
    if _bd and _dd.lower().startswith((_bd + "\\").lower()):
        _rest = base_rel(_dd[len(_bd) + 1:])
        if _rest and _rest.lower() != "download":
            opts["downloadFolder"] = _rest
    if sets.get("StepWait", "").isdigit() and int(sets["StepWait"]) != STEP_WAIT:
        opts["stepWait"] = int(sets["StepWait"])
    js_head = next((ln for ln in lines if ln.startswith("SET JsAct TO $" + _Q3)), "")
    if "PREFER = false" in js_head:
        opts["preferClickable"] = False
    if "BLUR = false" in js_head:
        opts["blurAfterFill"] = False
    if any(ln.startswith("# 画面が落ち着くまで待つ") for ln in lines):
        opts["waitIdle"] = True
    if any(ln.startswith("# ================= 結果を Excel にする") for ln in lines):
        opts["resultXlsx"] = True

    # ---- setup
    s0 = find(lambda ln: ln.startswith("# ================= セットアップ"))
    s1 = find(lambda ln: ln.startswith("# ================= 明細（CSV）"), s0)
    s1 = s1 if s1 >= 0 else len(lines)
    setup = []
    url = _robin_unstr(sets.get("TargetUrl", ""))
    for i in range(max(s0, 0), s1):
        ln = lines[i]
        if re.match(r"^# \[\d+\] ウィンドウサイズ", ln):
            vp = {"type": "setViewport"}
            if sets.get("WinW", "").isdigit():
                vp["width"] = int(sets["WinW"])
            if sets.get("WinH", "").isdigit():
                vp["height"] = int(sets["WinH"])
            setup.append(vp)
        elif re.match(r"^# \[\d+\] ページを開く", ln):
            setup.append({"type": "navigate", "url": url})
    moving = False
    origin = None
    for i in range(max(s0, 0), s1):
        ln = lines[i]
        if ln.startswith("# ---------- 起点画面まで進む"):
            moving = True
            continue
        a = act_at(i)
        if a and a[1] == "find":
            moving = False
            origin = a[0]
        elif a and moving and a[1] == "click":
            setup.append(framed({"type": "click", "selectors": sels(a[0])}, a))
    if origin is not None:
        derived = ""
        for c in origin:
            if c.startswith(("aria/", "text/")):
                derived = c.split("/", 1)[1].split("[")[0].strip()
                if derived:
                    break
        for ln in lines[max(s0, 0):s1]:
            m = _RX_HINT.search(ln)
            if m:
                if m.group(1) != derived:
                    batch["originHint"] = m.group(1)
                break
    if opts:
        batch["options"] = opts
    batch["setup"] = setup

    # ---- loop
    l0 = find(lambda ln: ("%RowId% / %RowKey% 開始" + _Q3) in ln)
    l1 = find(lambda ln: ln == "# ここまで来たら成功", l0)
    loop = []
    pend, extra = None, {}
    xf_cur = None
    xf_host = ""

    def push(st):
        """埋め込み画面（別のサイト）の中の操作なら、フレームの番号と crossFrame を戻す。"""
        if xf_cur is not None and st.get("type") not in ("comment", "screenshot"):
            st["frame"] = list(xf_cur)
            st["crossFrame"] = True
            if xf_host:
                st["frameHost"] = xf_host
        loop.append(st)
    for i in range(l0 + 1 if l0 >= 0 else len(lines), l1 if l1 >= 0 else len(lines)):
        ln = lines[i]
        if ln.startswith("# 埋め込み画面（別のサイト）の中へ切り替える frame="):
            tail = ln.split("frame=", 1)[1]
            xf_host = tail.split(" host=", 1)[1].strip() if " host=" in tail else ""
            try:
                xf_cur = json.loads(tail.split(" host=", 1)[0])
            except ValueError:
                xf_cur = None
        elif ln == "# 埋め込み画面から元の画面へ戻る":
            xf_cur = None
        elif re.match(r"^# (Enter|Tab|Escape) キーを押す", ln):
            pend, extra = "press", {"key": ln[2:].split(" ", 1)[0]}
        elif ln.startswith("SET KeyBody TO $" + _Q3) and pend == "press":
            st = {"type": "press", "key": extra.get("key", "Enter")}
            if extra.get("selectors"):
                st["selectors"] = extra["selectors"]
            push(st)
            pend, extra = None, {}
        elif ln.startswith("# 💬 "):
            push({"type": "comment", "text": unvar(ln[len("# 💬 "):])})
        elif ln.startswith("# エビデンス保存"):
            push({"type": "screenshot"})
        elif ln.startswith("# 一覧に検索欄が無い画面で"):
            pend, extra = "scrollFind", {}
        elif ln.startswith("# 画面に出た値を読み取って、結果 CSV の「"):
            pend, extra = "capture", {"name": ln.split("「", 1)[1].split("」", 1)[0]}
        elif ln.startswith("# ダウンロードしたファイルをエビデンスにする"):
            pend, extra = "download", {}
        elif ln.startswith("# 完了確認。"):
            pend, extra = "assertText", {}
        elif ln.startswith("LOOP WHILE AstFound = False AND AstWaited < ") and pend == "assertText":
            extra["timeout"] = int(ln.rsplit("<", 1)[1])
        elif ln.startswith("LOOP WHILE SclFound = False AND SclTries < ") and pend == "scrollFind":
            extra["tries"] = int(ln.rsplit("<", 1)[1])
        elif ln.startswith("SET DlName TO $" + _Q3) and loop and loop[-1]["type"] == "download":
            nm = unvar(_robin_unstr(ln[len("SET DlName TO $" + _Q3):-3]))
            if nm != shot:
                loop[-1]["name"] = nm
        elif ln.startswith("SET DlCheck TO $" + _Q3) and loop and loop[-1]["type"] == "download":
            try:
                loop[-1]["checkFile"] = json.loads(_robin_unstr(ln[len("SET DlCheck TO $" + _Q3):-3]))
            except ValueError:
                pass
        else:
            a = act_at(i)
            if a is None:
                continue
            cands, act, val = a[0], a[1], a[2]
            if pend == "press":
                if act in ("focus", "click"):
                    extra["selectors"] = sels(cands)
                continue
            if pend == "scrollFind":
                if act == "exists":
                    push({"type": "scrollFind", "text": unvar(val),
                                 "tries": extra.get("tries", 20)})
                    pend, extra = None, {}
                continue
            if act == "scroll":
                continue
            if pend == "capture":
                st = {"type": "capture"}
                if cands:
                    st["selectors"] = sels(cands)
                if act in ("after", "afterDigits"):
                    st["key"] = unvar(val)
                st["name"] = extra.get("name", "取得値")
                push(framed(st, a))
            elif pend == "download":
                st = {"type": "download", "selectors": sels(cands)}
                if act == "saveLink":
                    st["saveLink"] = True
                push(framed(st, a))
            elif pend == "assertText":
                st = {"type": "assertText", "text": unvar(val)}
                if extra.get("timeout"):
                    st["timeout"] = extra["timeout"]
                push(st)
            elif act == "fill":
                push(framed({"type": "change", "value": unvar(val), "selectors": sels(cands)}, a))
            elif act == "typeKeys":
                push(framed({"type": "change", "value": unvar(val), "selectors": sels(cands),
                             "typeKeys": True}, a))
            elif act == "click":
                push(framed({"type": "click", "selectors": sels(cands)}, a))
            else:
                notes.append(f"読めない操作を飛ばしました: {act}")
            pend, extra = None, {}
    # 数字だけにする capture（要素を指定するもの）は、目印の直後の 1 行で分かる
    ci = -1
    for i in range(l0 + 1 if l0 >= 0 else len(lines), l1 if l1 >= 0 else len(lines)):
        ln = lines[i]
        if ln.startswith("# 画面に出た値を読み取って、結果 CSV の「"):
            ci += 1
        elif ln == "# 数字以外を落として番号だけにする" or \
                (_act_args(ln) or [None, ""])[1] == "afterDigits":
            caps = [s for s in loop if s["type"] == "capture"]
            if 0 <= ci < len(caps):
                caps[ci]["extract"] = "digits"
    batch["loop"] = loop
    if l0 < 0 or not loop:
        notes.append("繰り返しの部分が見つかりませんでした")

    # ---- recover（失敗した次の件の前に起点へ戻る）
    r0 = find(lambda ln: ln == "IF PrevFailed THEN")
    r1 = find(lambda ln: ln.startswith("# 復帰の直後は画面が"), r0)
    recover = []
    if r0 >= 0 and r1 >= 0:
        auto = any(ln.startswith("# batch に recover が無いので") for ln in lines[r0 + 1:r1])
        for i in range(r0 + 1, r1):
            if lines[i].startswith("SET UrlBody TO"):
                if not auto:
                    recover.append({"type": "navigate"})
            else:
                recover.extend(section(i, i + 1))
    batch["recover"] = recover

    # ---- teardown
    t0 = find(lambda ln: ln.startswith("# ================= 後処理（batch の teardown）"))
    if t0 >= 0:
        t1 = find(lambda ln: ln.startswith("# ================= 後片付け"), t0)
        teardown = section(t0 + 1, t1 if t1 >= 0 else len(lines))
        if teardown:
            batch["teardown"] = teardown

    used = json.dumps(batch, ensure_ascii=False)
    lost = [c for n, c in sorted(cols.items()) if n > 1 and "{{" + c + "}}" not in used]
    if lost:
        notes.append("Robin の中で使われていない列は戻せません（動きは変わりません）: " + "、".join(lost))
    if not any(st["type"] == "setViewport" for st in setup) and "WinW" in sets and \
            (sets.get("WinW"), sets.get("WinH")) != (str(DEFAULT_WIN_W), str(DEFAULT_WIN_H)):
        notes.append(f"ウィンドウサイズ {sets.get('WinW')}×{sets.get('WinH')} は録画ではなく変換時の"
                     "指定です。同じにするには変換器でもう一度指定してください")
    notes.extend([
        "件数上限・プロキシ・ドライバー・保存先などの運用の設定はバッチ定義に入りません。"
        "変換器でもう一度指定してください",
        "ダブルクリックはクリックとして戻しています（Robin では同じ操作になるため）",
        "setup の入力とコメントは Robin に入らないので戻せません",
        "目印の候補は、変換のときに選び直したあとの形で戻っています",
    ])
    return batch, notes


# ------------------------------------------------------------
# 明細を Excel（.xlsx）で受け取る
#
# PAD の Excel アクションの書き方は、実機（Power Fx 無効のフロー）で写したもの。
# 値は TypedValues（中身の型のまま）で読む。PlainText だと 900000000001 が
# 9E+11 になる。日付は「2026/09/01 0:00:00」で来るので、後ろの時刻を落とす。
# ------------------------------------------------------------
DETAILS_SHEET = "明細"


def details_is_xlsx(path: str) -> bool:
    """明細ファイルが Excel か（拡張子で見る）。"""
    return str(path or "").lower().endswith((".xlsx", ".xlsm"))


def _robin_on_error(ind: str, var: str) -> list:
    """直前のアクションが失敗しても止めず、var を True にして次へ進む。"""
    return [f"{ind}ON ERROR", f"{ind}    SET {var} TO True", f"{ind}END"]


def flow_summary(batch: dict, details_from_result: bool) -> list:
    """変換したフローの、結果 CSV・共有フォルダの設定（入れ忘れに気づけるように出す）。"""
    own, src = result_files(batch, details_from_result)
    out = ["結果 CSV: " + own + (f"（明細は前のフローの結果 {src}）" if details_from_result else "")]
    carry = carry_cols(batch)
    if carry:
        out.append("結果 CSV に引き継ぐ明細の列: " + " / ".join(carry))
    sh = share_of(batch)
    if sh:
        what = "・".join(([SHARE_WHAT_SHOTS] if sh["shots"] else [])
                        + ([SHARE_WHAT_DOWNLOADS] if sh["downloads"] else []))
        out.append(f"共有フォルダ: {sh['folder']} に置く（{what}）")
    else:
        out.append("共有フォルダ: 置かない")
    return out


SHARE_WHAT_SHOTS = "エビデンス"
SHARE_WHAT_DOWNLOADS = "ダウンロードしたファイル"


RETRY_FIXED = ["結果", "理由", "エビデンス", "実行日時"]


# 流し始めのダイアログの文言。PAD のボタン名（はい・いいえ・キャンセル）は変えられないので、
# 題名を質問にし、ボタンごとに何が起きるかを先頭をそろえて並べる（実機で「どれを押せばよいか
# 分かりにくい」と言われた）。全角の空白で桁をそろえる
CRASH_ASK_MSG = ("止まった件：%CrashId%\n\n"
                 "この件は、EDI などで処理が済んでいますか？\n\n"
                 "　［はい］　　　済んでいる → 今回は流さない（結果は「成功」、エビデンスなし）\n"
                 "　［いいえ］　　済んでいない → 今回流す\n"
                 "　［キャンセル］分からない → 流さずにやめる（確かめてから流し直す）")
RETRY_ASK_MSG = ("%PrevNote%前回の結果（{res}）\n"
                 "　成功 %PrevOkN% 件　失敗 %PrevNg% 件　未実行 %PrevUndone% 件\n\n"
                 "　［はい］　　　続きから流す（成功した %PrevOkN% 件はそのまま）\n"
                 "　［いいえ］　　最初から全部流す（成功した件も、もう一度流す）\n"
                 "　［キャンセル］流さずにやめる")
CRASH_DONE_REASON = "前回この件の途中で止まったが、処理は済んでいると確かめた（エビデンスなし）"


def _robin_retry_ask(id_col: str, caps: list, res_name: str) -> list:
    """流し始めに前回の結果 CSV を見て、失敗・未実行の件だけ流し直すかをダイアログで聞く。

    ［はい］なら RetryMode = True（成功した件は前回の記録を残し、それ以外を流す）、
    ［いいえ］なら明細の最初から、［キャンセル］なら Halt。失敗も未実行も無ければ聞かない。
    前回の結果に、いまのフローの列がそろっていない（フローを作り直した）ときも聞かない。
    以前は Robin の RetryMode を手で True に書き換えていた。チームメンバーがメモ帳で
    直さずに済むように、ここで聞く。ボタンの値（Yes / No / Cancel）は実機で確かめた。"""
    i1, i2, i3, i4 = "    ", "        ", "            ", "                "
    E = _robin_str("")
    need = [id_col] + RETRY_FIXED + [c for c in caps if c not in RETRY_FIXED and c != id_col]
    out = ["# ---------- 前回の結果を見て、失敗・未実行の件だけ流し直すかを聞く ----------",
           f"# 結果 CSV（{res_name}）に「失敗」か「未実行」の行があれば、流し始めに聞く。",
           "#   ［はい］その件だけ流す（前回「成功」した件は、前回の記録をそのまま残す）",
           "#   ［いいえ］明細の最初から流す　［キャンセル］流さずにやめる",
           "# 無ければ聞かずに最初から流す。前回の結果の列が今のフローと違うときも聞かない。",
           "# 前回 PAD ごと止まった（印が「実行中」のまま）ときも聞く。止まった件があれば、その件を先に別の",
           "# ダイアログで聞く（EDI などで済んでいれば流さない。流すと二重に登録するおそれがあるため）。",
           "# PAD のボタン名は変えられないので、題名を質問にし、ボタンの説明を先頭にそろえて並べる",
           f"SET PrevOkIds TO {_robin_str(',')}",
           "SET KeptCount TO 0",
           "SET PrevCrash TO False",
           "SET CrashSkip TO False",
           f"SET CrashId TO {E}",
           f"SET PrevNote TO {E}",
           "IF (File.IfFile.Exists File: RunMark) THEN",
           f"{i1}SET MarkErr TO False",
           f"{i1}File.ReadTextFromFile.ReadTextAsList File: RunMark "
           "Encoding: File.TextFileEncoding.UTF8 Contents=> MarkLines"]
    out += _robin_on_error(i1, "MarkErr")
    out += [f"{i1}IF MarkErr = False THEN",
            f"{i2}IF MarkLines.Count > 0 THEN",
            f"{i3}SET MarkLn TO MarkLines[0]",
            f"{i3}Text.Replace.ReplaceText Text: MarkLn TextToFind: {_robin_str('実行中,')} "
            "IgnoreCase: False ReplaceWith: $'''%''%''' ActivateEscapeSequences: False "
            "ComparisonType: Text.TextComparisonType.Ordinal Result=> CrashId",
            f"{i3}IF CrashId <> MarkLn THEN",
            f"{i4}SET PrevCrash TO True",
            f"{i4}SET PrevNote TO " + _robin_str("（前回は途中で止まりました）\n"),
            _robin_log("前回は途中で止まりました（止まった件：%CrashId%）", i4),
            f"{i3}END",
            f"{i2}END",
            f"{i1}END",
            "END",
            "# 止まった件があれば、その件を先に聞く",
            f"IF PrevCrash AND CrashId <> {E} THEN",
            f"{i1}Display.ShowMessageDialog.ShowMessage Title: {_robin_str('前回は途中で止まりました')} Message: "
            + _robin_str(CRASH_ASK_MSG)
            + " Icon: Display.Icon.Warning Buttons: Display.Buttons.YesNoCancel "
            "DefaultButton: Display.DefaultButton.Button3 IsTopMost: True ButtonPressed=> CrashAns",
            f"{i1}IF CrashAns = {_robin_str('Yes')} THEN",
            f"{i1}    SET CrashSkip TO True",
            _robin_log("止まった件 %CrashId% は済んでいる → 今回は流さない", i1 + "    "),
            f"{i1}END",
            f"{i1}IF CrashAns = {_robin_str('No')} THEN",
            _robin_log("止まった件 %CrashId% は済んでいない → 今回流す", i1 + "    "),
            f"{i1}END",
            f"{i1}IF CrashAns = {_robin_str('Cancel')} THEN",
            f"{i1}    SET Halt TO True",
            f"{i1}    SET HaltReason TO {_robin_str('前回止まった件（%CrashId%）を確かめるため、流すのをやめました')}",
            f"{i1}END",
            "END",
            "IF Halt = False THEN",
           f"{i1}IF (File.IfFile.Exists File: ResultFile) THEN",
           f"{i2}SET PrevErr TO False",
           f"{i2}SET PrevMiss TO False",
           f"{i2}File.ReadTextFromFile.ReadTextAsList File: ResultFile "
           "Encoding: File.TextFileEncoding.UTF8 Contents=> PrevLines"]
    out += _robin_on_error(i2, "PrevErr")
    out += [f"{i2}IF PrevErr = False THEN",
            f"{i3}IF PrevLines.Count = 0 THEN",
            f"{i4}SET PrevMiss TO True",
            f"{i3}ELSE",
            f"{i4}SET PrevHead TO $''',%PrevLines[0]%,'''"]
    for c in need:
        out += [f"{i4}Text.Replace.ReplaceText Text: PrevHead TextToFind: {_robin_str(',' + c + ',')} "
                "IgnoreCase: False ReplaceWith: $'''%''%''' ActivateEscapeSequences: False "
                "ComparisonType: Text.TextComparisonType.Ordinal Result=> PrevRep",
                f"{i4}IF PrevRep = PrevHead THEN",
                f"{i4}    SET PrevMiss TO True",
                f"{i4}END"]
    out += [f"{i3}END",
            f"{i3}IF PrevMiss THEN",
            f"{i4}File.WriteText File: LogFile TextToWrite: "
            + _robin_str("前回の結果（%ResultFile%）の列が今のフローと違うので、再実行は聞かずに最初から流します")
            + " AppendNewLine: True IfFileExists: File.IfFileExists.Append Encoding: File.FileEncoding.UTF8",
            f"{i3}ELSE",
            f"{i4}File.ReadFromCSVFile.ReadCSV CSVFile: ResultFile "
            "Encoding: File.CSVEncoding.UTF8 TrimFields: True "
            "FirstLineContainsColumnNames: True "
            "ColumnsSeparator: File.CSVColumnsSeparator.Comma CSVTable=> PrevRows"]
    out += _robin_on_error(i4, "PrevErr")
    out += [f"{i3}END",
            f"{i2}END",
            f"{i2}IF PrevErr = False AND PrevMiss = False THEN",
            f"{i3}SET PrevNg TO 0",
            f"{i3}SET PrevUndone TO 0",
            f"{i3}SET PrevOkN TO 0",
            f"{i3}LOOP FOREACH PrevRow IN PrevRows",
            f"{i4}SET PrevId TO PrevRow['{id_col}']",
            f"{i4}SET PrevRes TO PrevRow['結果']",
            f"{i4}IF PrevRes = {_robin_str('失敗')} THEN",
            f"{i4}    SET PrevNg TO PrevNg + 1",
            f"{i4}END",
            f"{i4}IF PrevRes = {_robin_str('未実行')} THEN",
            f"{i4}    SET PrevUndone TO PrevUndone + 1",
            f"{i4}END",
            f"{i4}IF PrevRes = {_robin_str('成功')} THEN",
            f"{i4}    SET PrevOkN TO PrevOkN + 1",
            f"{i4}    SET PrevOkIds TO $'''%PrevOkIds%%PrevId%,'''",
            f"{i4}END",
            f"{i3}END",
            f"{i3}SET PrevTodo TO PrevNg + PrevUndone",
            f"{i3}IF PrevTodo > 0 OR PrevCrash THEN",
            f"{i4}Display.ShowMessageDialog.ShowMessage Title: {_robin_str('前回の続きから流しますか？')} Message: "
            + _robin_str(RETRY_ASK_MSG.format(res=res_name))
            + " Icon: Display.Icon.Question Buttons: Display.Buttons.YesNoCancel "
            "DefaultButton: Display.DefaultButton.Button1 IsTopMost: True ButtonPressed=> RetryAns",
            f"{i4}IF RetryAns = {_robin_str('Yes')} THEN",
            f"{i4}    SET RetryMode TO True",
            f"{i4}    File.WriteText File: LogFile TextToWrite: "
            + _robin_str("再実行：前回の成功 %PrevOkN% 件を残して、残りを流す（失敗 %PrevNg% 件・未実行 %PrevUndone% 件）")
            + " AppendNewLine: True IfFileExists: File.IfFileExists.Append Encoding: File.FileEncoding.UTF8",
            f"{i4}END",
            f"{i4}IF RetryAns = {_robin_str('Cancel')} THEN",
            f"{i4}    SET Halt TO True",
            f"{i4}    SET HaltReason TO {_robin_str('前回の結果を見て、流すのをやめました（キャンセル）')}",
            f"{i4}END",
            f"{i3}END",
            f"{i2}END",
            f"{i1}END",
            "END",
            "# 流し始めた印（PAD ごと止まったら、次に流したときに分かる）",
            "IF Halt = False THEN",
            f"{i1}File.WriteText File: RunMark TextToWrite: {_robin_str('実行中,')} "
            "AppendNewLine: True IfFileExists: File.IfFileExists.Overwrite Encoding: File.FileEncoding.UTF8",
            "END"]
    return out


def _robin_retry_keep(id_col: str, caps: list, carry_vals: str, ind: str, cap_blank: str = "") -> list:
    """再実行のとき、前回「成功」した件は流さずに、前回の記録をそのまま結果 CSV に書く。

    結果 CSV は毎回書き直すので、残さないと成功した件の記録（取った要求 ID など）が消える。"""
    i2, i3, i4 = ind + "    ", ind + "        ", ind + "            "
    vals = RETRY_FIXED[1:] + [c for c in caps if c not in RETRY_FIXED and c != id_col]
    out = [f"{ind}# 前回この件の途中で PAD ごと止まり、済んでいると答えた件は流さない。",
           f"{ind}# 「成功」で残す（「スキップ」だと、次の再実行で流し直してしまう）。エビデンスは無い",
           f"{ind}IF CrashSkip AND RowId = CrashId THEN",
           f"{i2}SET OkCount TO OkCount + 1",
           f"{i2}File.WriteText File: ResultFile TextToWrite: $'''%RowId%,%RowKey%,成功,"
           f"\"{CRASH_DONE_REASON}\",,"
           + cap_blank + "''' "
           "AppendNewLine: True IfFileExists: File.IfFileExists.Append Encoding: File.FileEncoding.UTF8",
           _robin_log("%RowId% / %RowKey% " + CRASH_DONE_REASON, i2),
           f"{i2}NEXT LOOP",
           f"{ind}END",
           f"{ind}# 再実行では、前回「成功」した件は流さずに、前回の記録をそのまま残す",
           f"{ind}IF RetryMode THEN",
           f"{i2}Text.Replace.ReplaceText Text: PrevOkIds TextToFind: {_robin_str(',%RowId%,')} "
           "IgnoreCase: False ReplaceWith: $'''%''%''' ActivateEscapeSequences: False "
           "ComparisonType: Text.TextComparisonType.Ordinal Result=> PrevOkRep",
           f"{i2}IF PrevOkRep <> PrevOkIds THEN"]
    for k in range(len(vals)):
        out.append(f"{i3}SET PrevV{k + 1} TO {_robin_str('')}")
    out += [f"{i3}LOOP FOREACH PrevRow IN PrevRows",
            f"{i4}SET PrevId TO PrevRow['{id_col}']",
            f"{i4}IF PrevId = RowId THEN"]
    for k, c in enumerate(vals):
        out.append(f"{i4}    SET PrevV{k + 1} TO PrevRow['{c}']")
    out += [f"{i4}    EXIT LOOP",
            f"{i4}END",
            f"{i3}END",
            f"{i3}SET KeptCount TO KeptCount + 1"]
    # 理由・エビデンス・実行日時、画面から取った値（要求 ID など）は前回のまま
    line = ("%RowId%,%RowKey%,成功,\"%PrevV1%\",\"%PrevV2%\",%PrevV3%"
            + "".join(f",\"%PrevV{k + 1}%\"" for k in range(3, len(vals))) + carry_vals)
    out += [f"{i3}File.WriteText File: ResultFile TextToWrite: $'''{line}''' "
            "AppendNewLine: True IfFileExists: File.IfFileExists.Append Encoding: File.FileEncoding.UTF8",
            f"{i3}NEXT LOOP",
            f"{i2}END",
            f"{ind}END"]
    return out


def _robin_check_columns(cols: list, from_result: bool, ind: str) -> list:
    """明細（CSV）に使う列がそろっているか、繰り返しを始める前に確かめる。足りなければ Halt。

    無いまま始めると、1 件目の SET Col2 TO Row['要求ID'] で PAD ごと止まり、
    「列またはプロパティ '要求ID' が見つかりません」としか出ない。実機では、前のフローの結果 CSV
    （pad_result.csv）が別のフローを流したときに上書きされ、要求ID の列が消えていた。
    1 行目（列名）を文字として読み、「,列名,」が含まれるかを見る（含まれていれば、その文字を
    消すと変わる）。SET には「エラー発生時」が付けられず、列を取り出すアクションも無いため。
    実機で、1 行目は「プロジェクト番号,発注番号,結果,…」のまま読めることを確かめた。
    Excel の明細は文字で読めないので確かめない。再実行のときも同じ明細を読むので確かめる。"""
    need = []
    for c in list(cols) + (["結果"] if from_result else ["skip"]):
        if c not in need:
            need.append(c)
    i2, i3 = ind + "    ", ind + "        "
    out = [f"{ind}# 使う列がそろっているか、始める前に確かめる（無いと途中で PAD ごと止まり、原因が分かりにくい）。",
           f"{ind}# 1 行目（列名）を文字で読み、「,列名,」を消して変わらなければ、その列は無い",
           f"{ind}SET MissCols TO {_robin_str('')}",
           f"{ind}IF Halt = False THEN",
           f"{i2}File.ReadTextFromFile.ReadTextAsList File: DetailsFile "
           "Encoding: File.TextFileEncoding.UTF8 Contents=> DetLines",
           f"{i2}SET DetHead TO $\'\'\',%DetLines[0]%,\'\'\'"]
    for c in need:
        out += [f"{i2}Text.Replace.ReplaceText Text: DetHead TextToFind: {_robin_str(',' + c + ',')} "
                "IgnoreCase: False ReplaceWith: $\'\'\'%\'\'%\'\'\' ActivateEscapeSequences: False "
                "ComparisonType: Text.TextComparisonType.Ordinal Result=> HeadRep",
                f"{i2}IF HeadRep = DetHead THEN",
                f"{i3}SET MissCols TO {_robin_str('%MissCols%「' + c + '」')}",
                f"{i2}END"]
    if from_result:
        why = ("前のフローの結果（%DetailsFile%）に、使う列 %MissCols% がありません。"
               "前のフローの「結果 CSV に引き継ぐ明細の列」に入っているか、別のフローを流して結果 CSV が"
               "上書きされていないかを確かめてください")
    else:
        why = "明細（%DetailsFile%）に、使う列 %MissCols% がありません。列名を確かめてください"
    out += [f"{ind}END",
            f"{ind}IF MissCols <> {_robin_str('')} THEN",
            f"{i2}SET Halt TO True",
            f"{i2}SET HaltReason TO {_robin_str(why)}",
            f"{ind}END"]
    return out


def _robin_read_xlsx(ind: str, csv_read: str) -> list:
    """明細を Excel から読む。"""
    i2, i3 = ind + "    ", ind + "        "
    out = [
        f"{ind}IF DetailsXlsx THEN",
        f"{i2}# 「{DETAILS_SHEET}」シートの 1 行目を列名として、すべての値を読む。",
        f"{i2}# 読み取り専用で開くので、誰かがこのファイルを開いていても読める。",
        f"{i2}SET XlsErr TO False",
        f"{i2}Excel.LaunchExcel.LaunchAndOpenUnderExistingProcess Path: DetailsFile "
        "Visible: False ReadOnly: True UseMachineLocale: False Instance=> DetailsExcel",
    ]
    out += _robin_on_error(i2, "XlsErr")
    out += [
        f"{i2}IF XlsErr THEN",
        f"{i3}SET Halt TO True",
        f"{i3}SET HaltReason TO {_robin_str('明細ファイル（%DetailsFile%）を開けませんでした')}",
        f"{i2}ELSE",
        f"{i3}Excel.SetActiveWorksheet.ActivateWorksheetByName Instance: DetailsExcel "
        f"Name: {_robin_str(DETAILS_SHEET)}",
    ]
    out += _robin_on_error(i3, "XlsErr")
    out += [
        f"{i3}IF XlsErr THEN",
        f"{i3}    SET Halt TO True",
        f"{i3}    SET HaltReason TO "
        f"{_robin_str('明細ファイルに「' + DETAILS_SHEET + '」シートがありません')}",
        f"{i3}ELSE",
        f"{i3}    # 中身の型のまま読む（文字で読むと 900000000001 が 9E+11 になる）",
        f"{i3}    Excel.ReadFromExcel.ReadAllCells Instance: DetailsExcel "
        "GetCellContentsMode: Excel.GetCellContentsMode.TypedValues "
        "FirstLineIsHeader: True RangeValue=> Rows",
        f"{i3}END",
        f"{i3}Excel.CloseExcel.Close Instance: DetailsExcel",
        f"{i2}END",
        f"{ind}ELSE",
        f"{i2}{csv_read}",
        f"{ind}END",
    ]
    return out


_XLSX_EMPTY_END = 20


def _robin_xlsx_skip_empty(ind: str) -> list:
    """Excel では、中身を消しただけの行も読まれる（使ったことのある範囲を全部読む）。
    ID が空の行は、ほかの列を取り出す前に飛ばす。空の行が続いたら明細は終わりとみなして抜ける。
    実機では、2 件の明細に、前に消した 7 行が付いて 9 行読まれ、その空回りで終わりが遅れた。"""
    return [f"{ind}# Excel では、中身を消しただけの行も読まれる。ID が空の行は、ほかの列を取り出す前に飛ばす。",
            f"{ind}# 空の行が {_XLSX_EMPTY_END} 行続いたら、明細はそこで終わりとみなして繰り返しを抜ける",
            f"{ind}IF Col1 = {_robin_str('')} THEN",
            f"{ind}    SET EmptyRun TO EmptyRun + 1",
            f"{ind}    IF EmptyRun >= {_XLSX_EMPTY_END} THEN",
            f"{ind}        EXIT LOOP",
            f"{ind}    END",
            f"{ind}    NEXT LOOP",
            f"{ind}END",
            f"{ind}SET EmptyRun TO 0"]


def _robin_xlsx_untime(ncols: int, ind: str) -> list:
    """Excel の日付は「2026/09/01 0:00:00」で来るので、後ろの時刻を落とす。"""
    out = [f"{ind}# Excel の日付は時刻付きで来るので、後ろの「 0:00:00」を落とす"]
    for i in range(1, ncols + 1):
        out.append(f"{ind}Text.Replace.ReplaceText Text: Col{i} "
                   f"TextToFind: {_robin_str(' 0:00:00')} IgnoreCase: False "
                   "ReplaceWith: $\'\'\'%\'\'%\'\'\' ActivateEscapeSequences: False "
                   f"ComparisonType: Text.TextComparisonType.Ordinal Result=> Col{i}")
    return out


# ------------------------------------------------------------
# 読み取った値を明細に書き込む（options.writeBack）
#
# 画面から読み取った値（capture）を、明細の同じ名前の列に 1 件ごとに書き込む。
# 手作業で明細にコピーしていた値が、そのまま次のフローの明細になる。
# - 空の欄にだけ書く。値が入っていて違うときは、結果の理由に「明細と違う」と残す。
#   writeBackOverwrite なら上書きする（前の値を理由に残す）。
# - 流し始めに、明細が開かれていないかを確かめ（開いていたら止める）、バックアップを作る。
# - 書く前に、その行の ID が今の件と同じかを確かめる（違えば書かない）。
# - Excel は先頭に ' を付けて文字として書く（12 桁の番号・日付が数値や日付にならない）。
# 書き方は実機で確かめた（writeback_test.robin）。
# ------------------------------------------------------------
WB_BACKUP_DIR = "明細バックアップ"
WB_MAX_COLS = 60


def write_back_of(batch: dict, details_from_result: bool):
    """明細への書き込みの設定。明細が前のフローの結果のとき・読み取りが無いときは None。"""
    o = (batch or {}).get("options") or {}
    if not o.get("writeBack") or details_from_result:
        return None
    names = [n for n in _capture_names(batch) if n != SHARE_COL]
    if not names:
        return None
    return {"names": names, "overwrite": bool(o.get("writeBackOverwrite"))}


def _wb_lock_cmd() -> str:
    """明細ファイルを、ほかから開けないように開いてみる PowerShell。開かれていれば終了コード 1。"""
    return ("SET WbLockCmd TO $'''powershell -NoProfile -Command \"try { $f = [IO.File]::Open("
            "\\'%DetailsFile%\\', \\'Open\\', \\'ReadWrite\\', \\'None\\'); $f.Close(); exit 0 } "
            "catch { exit 1 }\"'''")


def _robin_wb_log(text: str, ind: str) -> str:
    return (f"{ind}File.WriteText File: LogFile TextToWrite: {_robin_str('[明細への書き込み] ' + text)} "
            "AppendNewLine: True IfFileExists: File.IfFileExists.Append Encoding: File.FileEncoding.UTF8")


def _robin_wb_setup(wb: dict, xlsx: bool, id_col: str, stem: str) -> list:
    """流し始めの準備：開かれていないかの確認・バックアップ・書く列の確認。"""
    names = wb["names"]
    i1, i2, i3, i4 = "    ", "        ", "            ", "                "
    E = _robin_str("")
    out = ["# ================= 読み取った値を明細に書き込む準備 =================",
           "# 読み取った値（" + "・".join(names) + "）を、明細の同じ名前の列に 1 件ごとに書き込む。",
           "# " + ("値が入っている欄も上書きする（前の値は結果の理由に残す）" if wb["overwrite"]
                   else "空の欄にだけ書く。値が入っていて違うときは、結果の理由に「明細と違う」と残す"),
           "SET WbOn TO False",
           "SET WbOpen TO False",
           "SET DetRow TO 0",
           "IF Halt = False THEN",
           f"{i1}# 明細ファイルが開かれていたら止める（開いたままだと書き込めず、人の変更とぶつかる）",
           i1 + _wb_lock_cmd(),
           _dos("WbLockCmd", "WbLkOut", "WbLkErr", "WbLkExit", 60, i1),
           f"{i1}IF WbLkExit <> 0 THEN",
           f"{i2}SET Halt TO True",
           f"{i2}SET HaltReason TO {_robin_str('明細ファイル（%DetailsFile%）が開かれています。閉じてから流し直してください')}",
           f"{i1}ELSE",
           f"{i2}# 書き込む前の明細を「{WB_BACKUP_DIR}」フォルダに残す（名前に日時を付ける）",
           f"{i2}DateTime.GetCurrentDateTime.Local DateTimeFormat: DateTime.DateTimeFormat.DateAndTime "
           "CurrentDateTime=> WbDt",
           f"{i2}Text.ConvertDateTimeToText.FromCustomDateTime DateTime: WbDt "
           f"CustomFormat: {_robin_str('yyyyMMdd_HHmmss')} Result=> WbStamp",
           f"{i2}Folder.Create FolderPath: BaseDir FolderName: {_robin_str(WB_BACKUP_DIR)} Folder=> WbBkDirObj",
           f"{i2}SET WbErr TO False",
           f"{i2}File.Copy Files: DetailsFile Destination: {_robin_str('%BaseDir%' + chr(92) + WB_BACKUP_DIR)} "
           "IfFileExists: File.IfExists.Overwrite CopiedFiles=> WbBkCopied",
           f"{i2}File.RenameFiles.Rename Files: WbBkCopied NewName: {_robin_str(stem + '_バックアップ_%WbStamp%')} "
           "KeepExtension: True IfFileExists: File.IfExists.Overwrite RenamedFiles=> WbBkRen"]
    out += _robin_on_error(i2, "WbErr")
    out += [f"{i2}IF WbErr THEN",
            f"{i3}SET Halt TO True",
            f"{i3}SET HaltReason TO {_robin_str('明細のバックアップを作れませんでした（明細には書き込みません）')}",
            f"{i2}ELSE",
            _robin_wb_log("バックアップ: %WbBkRen[0].FullName%", i3),
            f"{i3}SET WbOn TO True"]
    if xlsx:
        out += [f"{i3}# 「{DETAILS_SHEET}」シートの 1 行目から、ID と書き込む列の位置を探す",
                f"{i3}SET WbIdCol TO 0"]
        out += [f"{i3}SET WbC{k + 1} TO 0" for k in range(len(names))]
        out += [f"{i3}# 明細は流し終わるまで開いたままにし、1 件ごとに上書き保存する（開け閉めの時間を省く）",
                f"{i3}SET WbErr TO False",
                f"{i3}Excel.LaunchExcel.LaunchAndOpenUnderExistingProcess Path: DetailsFile "
                "Visible: False ReadOnly: False UseMachineLocale: False Instance=> WbExcel"]
        out += _robin_on_error(i3, "WbErr")
        out += [f"{i3}IF WbErr THEN",
                f"{i3}    SET Halt TO True",
                f"{i3}    SET HaltReason TO {_robin_str('明細ファイル（%DetailsFile%）を書き込み用に開けませんでした')}",
                f"{i3}    SET WbOn TO False",
                f"{i3}ELSE",
                f"{i3}    SET WbOpen TO True",
                f"{i3}END",
                f"{i3}IF WbOpen THEN",
                f"{i3}Excel.SetActiveWorksheet.ActivateWorksheetByName Instance: WbExcel "
                f"Name: {_robin_str(DETAILS_SHEET)}",
                f"{i3}LOOP WbHc FROM 1 TO {WB_MAX_COLS} STEP 1",
                f"{i4}Excel.ReadFromExcel.ReadCell Instance: WbExcel StartColumn: WbHc StartRow: 1 "
                "GetCellContentsMode: Excel.GetCellContentsMode.FormattedTextValues CellValue=> WbHv",
                f"{i4}IF WbHv = {_robin_str(id_col)} THEN",
                f"{i4}    SET WbIdCol TO WbHc",
                f"{i4}END"]
        for k, nm in enumerate(names):
            out += [f"{i4}IF WbHv = {_robin_str(nm)} THEN",
                    f"{i4}    SET WbC{k + 1} TO WbHc",
                    f"{i4}END"]
        out += [f"{i3}END",
                f"{i3}IF WbIdCol = 0 THEN",
                f"{i3}    SET WbOn TO False",
                f"{i3}    Excel.CloseExcel.Close Instance: WbExcel",
                f"{i3}    SET WbOpen TO False",
                _robin_wb_log(f"「{DETAILS_SHEET}」シートの 1 行目に「{id_col}」列が無いので、明細には書き込みません",
                              i3 + "    "),
                f"{i3}END"]
        for k, nm in enumerate(names):
            out += [f"{i3}IF WbC{k + 1} = 0 THEN",
                    _robin_wb_log(f"明細に「{nm}」列が無いので、その値は書き込みません", i3 + "    "),
                    f"{i3}END"]
        out += [f"{i3}END"]
    else:
        out += [f"{i3}# 書き込み用に明細をもう一度読む（繰り返し中の明細とは別に持つ）",
                f"{i3}File.ReadFromCSVFile.ReadCSV CSVFile: DetailsFile Encoding: File.CSVEncoding.UTF8 "
                "TrimFields: True FirstLineContainsColumnNames: True "
                "ColumnsSeparator: File.CSVColumnsSeparator.Comma CSVTable=> WbRows"]
        out += [f"{i3}SET WbC{k + 1} TO False" for k in range(len(names))]
        out += [f"{i3}LOOP FOREACH WbHn IN WbRows.Columns"]
        for k, nm in enumerate(names):
            out += [f"{i4}IF WbHn = {_robin_str(nm)} THEN",
                    f"{i4}    SET WbC{k + 1} TO True",
                    f"{i4}END"]
        out += [f"{i3}END"]
        for k, nm in enumerate(names):
            out += [f"{i3}IF WbC{k + 1} = False THEN",
                    _robin_wb_log(f"明細に「{nm}」列が無いので、その値は書き込みません", i3 + "    "),
                    f"{i3}END"]
    out += [f"{i2}END", f"{i1}END", "END", ""]
    return out


def _robin_wb_write(wb: dict, xlsx: bool, id_col: str, caps: list, ind: str) -> list:
    """成功した件の、読み取った値を明細に書き込む。"""
    names = wb["names"]
    i2, i3, i4, i5 = ind + "    ", ind + "        ", ind + "            ", ind + "                "
    E = _robin_str("")
    out = [f"{ind}# 読み取った値を明細に書き込む（" + ("上書きする" if wb["overwrite"] else "空の欄にだけ") + "）",
           f"{ind}IF WbOn THEN"]
    if xlsx:
        i2, i3, i4, i5 = ind, ind + "    ", ind + "        ", ind + "            "
        out += [f"{i3}SET WbDirty TO False",
                f"{i3}# 1 行目が列名なので、明細の n 件目は n+1 行目。その行の ID が今の件かを確かめてから書く",
                f"{i3}SET WbRowNo TO DetRow + 1",
                f"{i3}Excel.ReadFromExcel.ReadCell Instance: WbExcel StartColumn: WbIdCol StartRow: WbRowNo "
                "GetCellContentsMode: Excel.GetCellContentsMode.FormattedTextValues CellValue=> WbCur",
                f"{i3}IF WbCur <> RowId THEN",
                f"{i4}SET WbNote TO {_robin_str('%WbNote%（明細の %WbRowNo% 行目が %RowId% ではないため、明細に書き込みませんでした）')}",
                f"{i3}ELSE"]
        for k, nm in enumerate(names):
            cap = f"Cap{caps.index(nm) + 1}"
            out += [f"{i4}IF WbC{k + 1} > 0 AND {cap} <> {E} THEN",
                    f"{i5}Excel.ReadFromExcel.ReadCell Instance: WbExcel StartColumn: WbC{k + 1} StartRow: WbRowNo "
                    "GetCellContentsMode: Excel.GetCellContentsMode.FormattedTextValues CellValue=> WbCur"]
            out += _wb_decide(nm, cap, i5,
                              f"Excel.WriteToExcel.WriteCell Instance: WbExcel "
                              f"Value: $'''\\'%{cap}%''' Column: WbC{k + 1} Row: WbRowNo", wb["overwrite"],
                              dirty=True)
            out += [f"{i4}END"]
        out += [f"{i3}END",
                f"{i3}IF WbDirty THEN",
                f"{i4}SET WbErr TO False",
                f"{i4}Excel.SaveExcel.Save Instance: WbExcel"]
        out += _robin_on_error(i4, "WbErr")
        out += [f"{i4}IF WbErr THEN",
                f"{i4}    SET WbNote TO {_robin_str('%WbNote%（明細を保存できませんでした）')}",
                f"{i4}END",
                f"{i3}END"]
    else:
        out += [f"{i2}SET WbIdx TO DetRow - 1",
                f"{i2}SET WbDirty TO False",
                f"{i2}SET WbCur TO WbRows[WbIdx]['{id_col}']",
                f"{i2}IF WbCur <> RowId THEN",
                f"{i3}SET WbNote TO {_robin_str('%WbNote%（明細の %DetRow% 件目が %RowId% ではないため、明細に書き込みませんでした）')}",
                f"{i2}ELSE"]
        for k, nm in enumerate(names):
            cap = f"Cap{caps.index(nm) + 1}"
            out += [f"{i3}IF WbC{k + 1} = True AND {cap} <> {E} THEN",
                    f"{i4}SET WbCur TO WbRows[WbIdx]['{nm}']"]
            out += _wb_decide(nm, cap, i4,
                              f"Variables.ModifyDataTableItem DataTable: WbRows "
                              f"ColumnNameOrIndex: {_robin_str(nm)} RowIndex: WbIdx Value: {cap}",
                              wb["overwrite"], dirty=True)
            out += [f"{i3}END"]
        out += [f"{i2}END",
                f"{i2}IF WbDirty THEN",
                f"{i3}SET WbErr TO False",
                f"{i3}File.WriteToCSVFile.WriteCSV VariableToWrite: WbRows CSVFile: DetailsFile "
                "CsvFileEncoding: File.CSVEncoding.UTF8 IncludeColumnNames: True "
                "IfFileExists: File.IfFileExists.Overwrite ColumnsSeparator: File.CSVColumnsSeparator.Comma"]
        out += _robin_on_error(i3, "WbErr")
        out += [f"{i3}IF WbErr THEN",
                f"{i3}    SET WbNote TO {_robin_str('%WbNote%（明細を保存できませんでした）')}",
                f"{i3}END",
                f"{i2}END"]
    out += [f"{ind}END"]
    return out


def _wb_decide(nm: str, cap: str, ind: str, write: str, overwrite: bool, dirty: bool = False) -> list:
    """欄が空なら書く。値があれば、上書きするか、違うことを理由に残す。"""
    E = _robin_str("")
    i2 = ind + "    "
    w = [f"{i2}{write}"] + ([f"{i2}SET WbDirty TO True"] if dirty else [])
    if overwrite:
        return ([f"{ind}IF WbCur <> {E} AND WbCur <> {cap} THEN",
                 f"{i2}SET WbNote TO {_robin_str('%WbNote%（明細の「' + nm + '」を上書き：前は %WbCur%）')}",
                 f"{ind}END",
                 f"{ind}IF WbCur <> {cap} THEN"] + w + [f"{ind}END"])
    return ([f"{ind}IF WbCur = {E} THEN"] + w
            + [f"{ind}ELSE",
               f"{i2}IF WbCur <> {cap} THEN",
               f"{i2}    SET WbNote TO {_robin_str('%WbNote%（明細の「' + nm + '」と違う：明細は %WbCur%）')}",
               f"{i2}END",
               f"{ind}END"])


def _robin_result_xlsx(ncols: int) -> list:
    """結果 CSV から、見る用の xlsx を作る。名前に日時を付けて、前回の分を
    開いたままでも保存できるようにする。値は ' を付けて文字のまま書く。"""
    out = [
        "# ================= 結果を Excel にする =================",
        "# 結果 CSV から、見る用の pad_result_日時.xlsx を作る（CSV はそのまま残る）。",
        "# 値の先頭に ' を付けて文字のまま書く。付けないと 900000000001 が 9E+11 に、",
        "# 0012 が 12 になる。作れなかったときも CSV は使える。",
        "SET XlsNote TO $\'\'\'\'\'\'",
        "IF Halt = False THEN",
        "    DateTime.GetCurrentDateTime.Local "
        "DateTimeFormat: DateTime.DateTimeFormat.DateAndTime CurrentDateTime=> XlsDt",
        f"    Text.ConvertDateTimeToText.FromCustomDateTime DateTime: XlsDt "
        f"CustomFormat: {_robin_str('yyyyMMdd_HHmmss')} Result=> XlsStamp",
        "    SET ResultXlsx TO $\'\'\'%BaseDir%\\\\pad_result_%XlsStamp%.xlsx\'\'\'",
        "    File.ReadFromCSVFile.ReadCSV CSVFile: ResultFile "
        "Encoding: File.CSVEncoding.UTF8 TrimFields: False "
        "FirstLineContainsColumnNames: False "
        "ColumnsSeparator: File.CSVColumnsSeparator.Comma CSVTable=> ResRows",
        "    SET XlsErr TO False",
        "    Excel.LaunchExcel.LaunchUnderExistingProcess Visible: False "
        "UseMachineLocale: False Instance=> ResExcel",
        "    SET ResR TO 0",
        "    LOOP FOREACH ResRow IN ResRows",
        "        SET ResR TO ResR + 1",
    ]
    for c in range(ncols):
        out.append(f"        Excel.WriteToExcel.WriteCell Instance: ResExcel "
                   f"Value: $\'\'\'\\\'%ResRow[{c}]%\'\'\' Column: {c + 1} Row: ResR")
    out += [
        "    END",
        "    Excel.CloseExcel.CloseAndSaveAs Instance: ResExcel "
        "DocumentFormat: Excel.ExcelFormat.OpenXmlWorkbook DocumentPath: ResultXlsx",
    ]
    out += _robin_on_error("    ", "XlsErr")
    out += [
        "    IF XlsErr THEN",
        "        Excel.CloseExcel.Close Instance: ResExcel",
        "        SET XlsNote TO $\'\'\'  （結果の Excel は作れませんでした。CSV を使ってください）\'\'\'",
        "    ELSE",
        "        SET XlsNote TO $\'\'\'  結果Excel: %ResultXlsx%\'\'\'",
        "    END",
        "END",
        "",
    ]
    return out


# ------------------------------------------------------------
# 埋め込みと中身の比べ合わせ（PAD で手直しされたかを見つける）
#
# 埋め込みは変換したときのバッチ定義。PAD で Robin を直すと、埋め込みは
# 直す前のまま残る。そこで次の 2 つを読み解いて比べる。
#   A: 埋め込みからもう一度作った Robin を読み解いたもの（直す前）
#   B: 実際の Robin を読み解いたもの（直した後）
# どちらも読み解いた形なので、読み解きで落ちる情報（setup の入力など）は
# 両方で同じように落ち、それが違いとして出ることはない。
# 読み解けない形の手直し（PAD でアクションを足したなど）は、区画ごとの
# 行を比べて「読み解けない手直しがあります」と知らせる。
# ------------------------------------------------------------
_SEC_NAMES = (("setup", "setup"), ("loop", "loop"), ("recover", "recover"),
              ("teardown", "teardown"))


def _step_label(st: dict) -> str:
    """ステップを 1 行で表す（違いの一覧に使う）。"""
    t = st.get("type", "")
    sel = ""
    if st.get("selectors"):
        sel = str((st["selectors"][0] or [""])[0])
    if t in ("click", "doubleClick"):
        return f"クリック {sel}"
    if t == "change":
        return f"入力 {sel}「{st.get('value', '')}」"
    if t == "navigate":
        return f"ページを開く {st.get('url', '')}"
    if t == "setViewport":
        return f"ウィンドウサイズ {st.get('width', '')}×{st.get('height', '')}"
    if t == "assertText":
        tm = f"（最大 {st['timeout']} 秒）" if st.get("timeout") else ""
        return f"完了確認「{st.get('text', '')}」{tm}"
    if t == "capture":
        return f"読み取り「{st.get('name', '')}」"
    if t == "scrollFind":
        return f"スクロールして探す「{st.get('text', '')}」"
    if t == "download":
        chk = check_of(st)
        return (f"ダウンロード {sel}" + ("（リンク先を保存）" if st.get("saveLink") else "")
                + (f"（確かめる {chk['cells']}）" if chk else ""))
    if t == "screenshot":
        return "エビデンス"
    if t == "press":
        return f"{st.get('key', 'Enter')} キー"
    if t == "comment":
        return f"コメント「{st.get('text', '')}」"
    return t


def _step_detail(st: dict) -> str:
    """_step_label で見分けられないときの詳しい表し方（目印の候補と値をすべて）。"""
    parts = [_step_label(st).split(" ")[0]]
    if st.get("selectors"):
        parts.append(" / ".join(str((g or [""])[0]) for g in st["selectors"]))
    for k in ("value", "text", "key", "name", "extract", "timeout", "tries", "url", "saveLink"):
        if k in st:
            parts.append(f"{k}={st[k]}")
    if check_of(st):
        parts.append("checkFile=" + json.dumps(check_of(st), ensure_ascii=False))
    return " ".join(parts)


def _diff_steps(name: str, old: list, new: list) -> list:
    """2 つのステップの並びの違いを、人が読める行にする。

    最長の共通部分（LCS）で並びをそろえ、続けて消えたものと増えたものは
    前から順に「変わった」として組にする。番号は直した後（new）の数え方。"""
    a = [_canon_json(s) for s in old]
    b = [_canon_json(s) for s in new]
    n, m = len(a), len(b)
    dp = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            dp[i][j] = dp[i + 1][j + 1] + 1 if a[i] == b[j] else max(dp[i + 1][j], dp[i][j + 1])
    ops, i, j = [], 0, 0
    while i < n or j < m:
        if i < n and j < m and a[i] == b[j]:
            ops.append(("=", i, j))
            i += 1
            j += 1
        elif j >= m or (i < n and dp[i + 1][j] >= dp[i][j + 1]):
            ops.append(("-", i, j))
            i += 1
        else:
            ops.append(("+", i, j))
            j += 1
    out, k = [], 0
    while k < len(ops):
        if ops[k][0] == "=":
            k += 1
            continue
        run = []
        while k < len(ops) and ops[k][0] != "=":
            run.append(ops[k])
            k += 1
        dels = [o for o in run if o[0] == "-"]
        adds = [o for o in run if o[0] == "+"]
        for d, ad in zip(dels, adds):
            lo, ln = _step_label(old[d[1]]), _step_label(new[ad[2]])
            if lo == ln:
                # 1 行の表し方が同じなら、目印の候補をすべて並べて違いを見せる
                lo, ln = _step_detail(old[d[1]]), _step_detail(new[ad[2]])
            out.append(f"{name} {ad[2] + 1} 番目：「{lo}」→「{ln}」")
        for d in dels[len(adds):]:
            out.append(f"{name}：「{_step_label(old[d[1]])}」がなくなった"
                       f"（{d[2]} 番目の後）")
        for ad in adds[len(dels):]:
            out.append(f"{name} {ad[2] + 1} 番目に追加：「{_step_label(new[ad[2]])}」")
    return out


def _robin_regions(text: str) -> dict:
    """区画ごとの、コメントと空行を除いた行（読み解けない手直しを見つける用）。"""
    lines = [ln.strip() for ln in str(text).replace("\r\n", "\n").replace("\r", "\n").split("\n")]

    def cut(start, end):
        s = next((i for i, ln in enumerate(lines) if start(ln)), -1)
        if s < 0:
            return []
        e = next((i for i in range(s + 1, len(lines)) if end(lines[i])), len(lines))
        return [ln for ln in lines[s + 1:e] if ln and not ln.startswith("#")]

    return {
        "setup": cut(lambda ln: ln.startswith("# ---------- 起点画面まで進む"),
                     lambda ln: ln.startswith("# ---------- セットアップ失敗を検知")),
        "loop": cut(lambda ln: ("%RowId% / %RowKey% 開始" + _Q3) in ln,
                    lambda ln: ln == "# ここまで来たら成功"),
        "recover": cut(lambda ln: ln == "IF PrevFailed THEN",
                       lambda ln: ln.startswith("# 復帰の直後は画面が")),
        "teardown": cut(lambda ln: ln.startswith("# ================= 後処理（batch の teardown）"),
                        lambda ln: ln.startswith(("# ================= 後片付け",
                                                  "# ================= 結果を Excel にする"))),
    }


def compare_embed(text: str, regenerated: str):
    """埋め込みから作り直した Robin（regenerated）と、実際の Robin の違い。

    戻り値は (違いの行のリスト, 直す前の読み解き, 直した後の読み解き)。
    違いが空なら手直しは無い。"""
    old, _ = parse_robin(regenerated)
    new, _ = parse_robin(text)
    if old is None or new is None:
        return [], old, new
    out = []
    for key, label in (("title", "タイトル"), ("originHint", "起点の目印")):
        if old.get(key, "") != new.get(key, ""):
            out.append(f"{label}：「{old.get(key, '')}」→「{new.get(key, '')}」")
    ra, rb = _robin_regions(regenerated), _robin_regions(text)
    for key, name in _SEC_NAMES:
        d = _diff_steps(name, old.get(key) or [], new.get(key) or [])
        out.extend(d)
        if not d and ra.get(key) != rb.get(key):
            extra = [ln for ln in rb.get(key) or [] if ln not in (ra.get(key) or [])]
            ex = extra[0] if extra else next(
                (ln for ln in ra.get(key) or [] if ln not in (rb.get(key) or [])), "")
            if len(ex) > 80:
                ex = ex[:80] + "…"
            out.append(f"{name}：読み解けない形の手直しがあります（例: {ex}）")
    return out, old, new


def _regenerate_robin(batch: dict, details_from_result: bool, id_col: str,
                      xlsx: bool = False, wait_idle=None) -> str:
    """埋め込みのバッチ定義から、比べるための Robin を作り直す（中身だけ見る）。

    ID 列は実際の Robin と同じにする（列の番号 %Col1% などがそろうように）。"""
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        fp = os.path.join(td, "regen.robin.txt")
        write_robin(batch, r"C:\temp\details.xlsx" if xlsx else r"C:\temp\details.csv",
                    id_col, fp,
                    details_from_result=details_from_result, wait_idle=wait_idle)
        with open(fp, encoding="utf-8") as f:
            return f.read()


def merge_edited(embedded: dict, old: dict, parsed: dict, diffs: list) -> dict:
    """手直し後のバッチ定義。埋め込みを元に、違いのあった区画だけ読み解いた形にする。

    setup は、ページの URL とウィンドウサイズだけの違いならその値だけ直す
    （ログインの入力やコメントを残すため）。クリックの違いがあれば読み解いた形に入れ替える。"""
    out = json.loads(json.dumps(embedded))
    for key in ("title", "originHint"):
        if embedded.get(key, "") != parsed.get(key, ""):
            if parsed.get(key):
                out[key] = parsed[key]
            else:
                out.pop(key, None)
    for key, name in _SEC_NAMES:
        if not any(d.startswith(name + " ") or d.startswith(name + "：") for d in diffs):
            continue
        if key == "setup":
            pe = [s for s in parsed.get("setup") or [] if s["type"] == "click"]
            oe = [s for s in old.get("setup") or [] if s["type"] == "click"]
            if pe == oe:
                nav = next((s for s in parsed["setup"] if s["type"] == "navigate"), None)
                vp = next((s for s in parsed["setup"] if s["type"] == "setViewport"), None)
                for s in out.get("setup") or []:
                    if s["type"] == "navigate" and nav:
                        s["url"] = nav["url"]
                    if s["type"] == "setViewport" and vp:
                        s.update({k: vp[k] for k in ("width", "height") if k in vp})
                continue
        if parsed.get(key) or key in ("setup", "loop", "recover"):
            out[key] = parsed.get(key) or []
        else:
            out.pop(key, None)
    return out


# ------------------------------------------------------------
# 開くページ（TargetUrl）
#
# 録画は「録画を始めたときの画面」の URL を持つ。ログインしてから録画すると、
# ログイン後の URL（その時だけ有効な値が付いたもの）になり、次の実行では開けない。
# 変換器で入り口の URL に直せるようにし、バッチ定義（setup の navigate）に残す。
# ------------------------------------------------------------
# その時だけ有効な値によく使われる名前（Oracle EBS の oas / _ti、Java の jsessionid など）
_SESSION_PARAMS = ("jsessionid", "oas", "_ti", "transactionid", "sessionid", "session",
                   "sid", "token", "access_token", "code", "state", "ticket")


def get_target_url(batch: dict) -> str:
    """setup の最初の navigate の URL（無ければ空）。"""
    for st in batch.get("setup") or []:
        if st.get("type") == "navigate":
            return str(st.get("url") or "")
    return ""


def set_target_url(batch: dict, url: str) -> dict:
    """開くページを url にしたバッチ定義（写し）を返す。url が空なら変えない。

    setup に navigate があれば最初のものを書き換え、無ければウィンドウサイズの後ろに足す。"""
    url = str(url or "").strip()
    out = json.loads(json.dumps(batch))
    if not url:
        return out
    setup = out.setdefault("setup", [])
    for st in setup:
        if st.get("type") == "navigate":
            st["url"] = url
            return out
    k = 0
    while k < len(setup) and setup[k].get("type") == "setViewport":
        k += 1
    setup.insert(k, {"type": "navigate", "url": url})
    return out


def session_params_in_url(url: str) -> list:
    """URL の中の、その時だけ有効な値らしい項目の名前（ログイン後の URL の見分け）。"""
    q = str(url or "")
    q = q.split("#", 1)[0]
    found = []
    for part in re.split(r"[?&;]", q)[1:]:
        name = part.split("=", 1)[0].strip().lower()
        if name in _SESSION_PARAMS and name not in found:
            found.append(name)
    return found


def _warn_session_url(url: str) -> None:
    """開くページがログイン後の URL らしければ知らせる（次の実行では開けないため）。"""
    found = session_params_in_url(url)
    if found:
        print(f"  ⚠ 開くページ（TargetUrl）がログイン後の URL のようです（{' / '.join(found)} は"
              "その時だけ有効な値）。ログイン前の入り口の URL を --target-url で指定してください")


def robin_to_batch(text: str, use_embedded: bool = False):
    """Robin からバッチ定義を得る。埋め込みがあればそれを、無ければ読み解く。

    埋め込みがあるときは、PAD で手直しされていないかを比べる。手直しがあれば
    手直し後の形（違いのあった区画だけ読み解いたもの）を返し、notes に違いを並べる。
    use_embedded=True なら、手直しがあっても埋め込み（直す前）をそのまま返す。

    戻り値は (batch, how, notes)。how は "embed"（埋め込み）/ "edited"（埋め込みに
    手直しを反映）/ "parse"（読み解き）/ ""（どちらもできなかった）。"""
    text = pad_copy_normalize(text)
    got, why = extract_batch_from_robin(text)
    if got is not None:
        parsed, _ = parse_robin(text)
        popt = (parsed or {}).get("options") or {}
        idc = popt.get("idCol") or (got.get("options") or {}).get("idCol") or "ID"
        diffs, old, new = compare_embed(
            text, _regenerate_robin(got, bool(popt.get("detailsFromResult")), idc,
                                    "SET DetailsXlsx TO True" in text,
                                    bool(popt.get("waitIdle"))))
        if not diffs:
            return got, "embed", []
        head = (f"この Robin は、変換したあとに PAD などで手直しされています（{len(diffs)} か所）。")
        if use_embedded:
            return got, "embed", [head + "埋め込み（手直しの前）を使いました"] + diffs
        return (merge_edited(got, old, new, diffs), "edited",
                [head + "手直しを反映しました（直す前を使うときは埋め込みを選んでください）"] + diffs)
    if "PADBATCH v1" in text:
        # 埋め込みはあるが壊れている。読み解きで代わりに組み立てる
        batch, notes = parse_robin(text)
        if batch is None:
            return None, "", [why] + notes
        return batch, "parse", [why + "。代わりに Robin を読み解きました"] + notes
    batch, notes = parse_robin(text)
    if batch is None:
        return None, "", notes
    return batch, "parse", notes


def write_robin(batch: dict, details_path: str, id_col: str, path: str,
                shot_name: str = "@ID@__@KEY@__@STAMP@",
                download_dir: str = "",
                details_from_result: bool = False,
                driver_exe: str = r"C:\temp\msedgedriver.exe",
                out_dir: str = r"C:\temp", proxy: str = "",
                auto_driver: bool = False,
                browser: str = "edge",
                proxy_auto: bool = True,
                max_items: int = 1,
                win_w: int = 0,
                win_h: int = 0,
                driver_dir: str = "",
                step_wait=None,
                prefer_clickable=None,
                blur_after_fill=None,
                wait_idle=None,
                show_driver_info: bool = True,
                result_xlsx=None,
                share_root: str = "") -> str:
    """PAD に貼り付けられる Robin コードを生成する。

    PAD のフローデザイナーはアクションのコピー＆ペーストにテキスト（Robin）を使うため、
    生成したコードをキャンバスに貼り付ければフローが組み上がる。

    生成されるフローの構造（docs/PAD_WebDriver.md と対応）:
      setup   … ドライバ起動 → セッション → ログイン → 起点へ移動 → 失敗検知(Halt)

    driver_dir はドライバーの置き場所（フォルダ）。ファイル名はブラウザーごとに
    msedgedriver.exe / chromedriver.exe と決まっているので、フォルダだけ受け取る。
    空なら driver_exe のフォルダを使う（--driver-exe との互換のため）。
    win_w / win_h が 0 なら、録画の setViewport、無ければ 1250×900 を使う。
      loop    … skip 判定 / 再実行絞り込み / 件数上限 / 復帰 / 1 件分の操作 / エビデンス
      recover … 失敗した件のあと、次の件の前に起点へ戻す（batch の recover を使う）
    """
    # 埋め込みは、生成の途中で batch に手が入る前の形で作っておく
    embed = batch_embed_lines(batch)
    site = site_settings(batch, step_wait, prefer_clickable, blur_after_fill, wait_idle)
    # 画面が落ち着くまで待つ（オンのときだけ、各操作の前に待ちを入れる。既定はオフ）
    _GEN["idle"] = bool(site["waitIdle"])
    _GEN["frame"] = None
    # 共有フォルダ（Box Drive など）へのコピー。バッチ定義で決まり、置き場所は PC の設定
    share = share_of(batch)
    _GEN["share_cap"] = None
    js_one = js_act_oneline(site["preferClickable"], site["blurAfterFill"])
    drv_dir = _driver_dir(driver_dir, driver_exe)
    max_items = _clamp_max_items(max_items)
    win_w, win_h = _window_size(batch.get("setup", []), win_w, win_h, (batch or {}).get("options"))
    details_path, download_dir, id_col = flow_files(batch, out_dir, details_path, download_dir, id_col)
    id_col = id_col or "ID"
    # ID 列を必ず Col1 にそろえる（明細 CSV の先頭列 = ID という運用に合わせる）
    cols: list = [id_col]
    L: list = []
    A = L.append

    setup = batch.get("setup", [])
    loop_steps = batch.get("loop", [])
    # 起点画面の判定に使う「ループ最初の操作対象」。手動ログインの案内でも
    # 「何が見える画面まで進むのか」を出したいので、ここで先に求めておく。
    # 明細の値を含む候補は、1 件目の値が分からないので判定に使えない。
    first_target = None
    for _st in loop_steps:
        if _st.get("type") in ("click", "doubleClick", "change"):
            _cands = _robin_filter_candidates(_candidates(_st))
            if _cands and not any("{{" in c for c in _cands):
                first_target = _cands
            break
    origin_hint = _origin_hint(batch, first_target or [])
    recover = batch.get("recover", [])
    teardown = batch.get("teardown", [])

    # 列名を先に確定させる（結果 CSV のヘッダーで業務キーの列名が必要）
    for _sec in (setup, loop_steps, recover, teardown):
        _prescan_cols(_sec, cols)
    # ID 列と業務キーは、操作で使う列で決める（下で足す列は業務キーにしない）
    key_cols = list(cols)
    key_head = key_cols[1] if len(key_cols) > 1 else "業務キー"
    # 結果 CSV の名前（このフロー・前のフロー）と、結果 CSV に引き継ぐ明細の列
    own_res, src_res = result_files(batch, details_from_result)
    # 画面から取る値（要求ID など）は、入れなくても結果 CSV に残る。明細の列として探さない
    carry = [c for c in carry_cols(batch) if c not in _capture_names(batch)]
    # エビデンス名・共有フォルダの {{列名}} と引き継ぐ列も、始める前の点検に入れる。
    # 無い列を 1 件目で読みに行くと、PAD ごと止まって原因が分かりにくいため
    _marks = [m.group(1) for m in _COL_MARK.finditer(str(shot_name))]
    if share:
        _marks += [m.group(1) for m in _COL_MARK.finditer(str(share["folder"]))]
    for _c in _marks + carry:
        if _c not in cols:
            cols.append(_c)
    # ダウンロードだけで画面を撮らないフローは、エビデンスの列に落ちてきたファイルの場所を入れる
    dl_only = (any(s.get("type") == "download" for s in loop_steps)
               and not any(s.get("type") == "screenshot" for s in loop_steps))
    # 別のサイトの埋め込み画面の中の操作・キーの操作があるか（要る命令の URL だけを用意する）
    uses_xframe = any(_xframe_of(s) for s in loop_steps)
    xhosts = sorted({_frame_host(s) for s in loop_steps if _xframe_of(s) and _frame_host(s)})
    uses_press = any(s.get("type") == "press" or (s.get("type") == "change" and s.get("typeKeys"))
                     for s in loop_steps)

    # 起点へ戻る URL（recover が空のときのフォールバックに使う）
    start_url = ""
    for st in setup:
        if st.get("type") == "navigate":
            start_url = st.get("url", "")
            break

    A("# ============================================================")
    A("# 自動生成 PADコード(Robin)")
    A("# ============================================================")
    A("# 【メモ欄】自動で分かる範囲を初期値として入れてある。適宜書き換えて使う。")
    _mtitle = _safe_comment(str(batch.get("title", "")).strip(), cols)
    _mloop = len([s for s in loop_steps if s.get("type") != "comment"])
    _dl_dir, _dl_json = _download_dir(out_dir, download_dir)
    # 画面から読み取る値。結果 CSV の列になり、次のバッチの明細に渡せる。
    caps = _capture_names(batch)
    # 共有フォルダに置いた場所（または「置けませんでした」）は、結果 CSV のいちばん右の列にする
    if share:
        caps = caps + [SHARE_COL]
        _GEN["share_cap"] = f"Cap{len(caps)}"
    # 明細が Excel（.xlsx）なら、PAD の Excel アクションで「明細」シートを読み、
    # 最後に結果 CSV から見る用の xlsx を作る。前のバッチの結果を読むときは CSV。
    xlsx = details_is_xlsx(details_path) and not details_from_result
    # 読み取った値を明細にも書き込むか（明細が前のフローの結果のときは書かない）
    wb = write_back_of(batch, details_from_result)
    # 結果 CSV に引き継ぐ明細の列は、いちばん右に足す（すでにある列名と同じものは足さない）
    _fixed = [id_col, key_head, "結果", "理由", "エビデンス", "実行日時"] + caps
    carry = [c for c in carry if c not in _fixed]
    _carry_head = "".join("," + c for c in carry)
    _carry_vals = "".join(',"' + _to_robin_var("{{" + c + "}}", cols) + '"' for c in carry)
    _cap_blank = "," * len(caps) + _carry_vals
    _cap_vals = "".join(f",%Cap{i + 1}%" for i in range(len(caps))) + _carry_vals
    # 成功の行の理由。共有フォルダに置けなかったときだけ、そのことが入る
    # 成功の理由：共有フォルダに置けなかった・エビデンスを保存できなかった、を残す
    has_shot = any(s.get("type") == "screenshot" for s in loop_steps)
    _ok_parts = ("%ShareWarn%" if share else "") + ("%ShotWarn%" if has_shot else "") + ("%WbNote%" if wb else "")
    _ok_reason = f'"{_ok_parts}"' if _ok_parts else ""
    _mkeys = " ／ ".join(key_cols[1:]) if len(key_cols) > 1 else "なし"
    A(f"# タイトル: {_mtitle}")
    A(f"# 処理内容：明細 1 件につき {_mloop} 操作を繰り返す"
      f"（ID列: {id_col} ／ 業務キー: {_mkeys}）")
    if start_url:
        A(f"#           開始URL: {start_url}")
    # 変換環境が Linux/macOS でも Windows パスの末尾を取り出せるようにする
    _mcsv = details_path.replace("\\", "/").rstrip("/").split("/")[-1]
    A(f"#           明細CSV: {_mcsv}")
    A(f"#           BaseDir: {out_dir}")
    A(f"#           エビデンス名: {shot_fmt(shot_name)}")
    A(f"#           ダウンロード保存先: {_dl_dir}")
    A(f"# 備考：{datetime.now():%Y/%m/%d} 生成 ／ ブラウザー={browser}"
      f" ／ ドライバー自動取得={'有効' if auto_driver else '無効'}"
      f" ／ プロキシ自動={'有効' if proxy_auto else '無効'}"
      f" ／ プロキシ={proxy or '未使用'}")
    A(f"#       MaxItems={max_items} ／ ウィンドウ={win_w}×{win_h}"
      f" ／ ドライバー置き場所={drv_dir}"
      + ("" if show_driver_info else " ／ ドライバー確認=出さない"))
    A(f"#       サイトの設定: 待つ上限={site['stepWait']} 秒"
      f" ／ 押せる要素を優先={'有効' if site['preferClickable'] else '無効'}"
      f" ／ 入力後にフォーカスを外す={'有効' if site['blurAfterFill'] else '無効'}"
      + (" ／ 画面が落ち着くまで待つ=有効" if site["waitIdle"] else ""))
    A("# ============================================================")
    A("# LLM-Browser-Agent　PAD版　https://github.com/Iwamoto-Ai")
    A("# Apache License 2.0　Copyright 2026 岩本 剛 (Iwamoto-Ai).")
    A(f"# 変換器：{CONVERTER_KIND} v{CONVERTER_VERSION}")
    A("# ============================================================")
    A("")
    A("# --- 接続先：環境を切り替えるときはここを直す ---")
    A("# 練習サイト  : file:///C:/temp/index.html")
    A("# 本番サイト  : https://… （実環境の URL）")
    A(f"SET TargetUrl TO {_robin_str(start_url)}")
    A("")
    A("# --- プロキシ：社外へ出るときに指定する ---")
    A("# WebDriver が起動するブラウザーは素のプロファイルで、Windows のプロキシ設定を")
    A("# 引き継がない。社内プロキシ経由でしか外部に出られない環境では下を有効にする。")
    A("# ※ 対象サイトだけでなく、**WebDriver の自動取得もここを通る**。")
    A("#   練習サイトのようにローカルのファイルを開く場合でも、ドライバーは外から")
    A("#   取ってくるので True が要る。とくに Chrome は版の問い合わせに")
    A("#   googlechromelabs.github.io へ出るため、Edge が動いても Chrome だけ")
    A("#   失敗することがある。")
    A("# 対象サイトへの通信は localhost と file:// なら直結だが、それとは別に")
    A("# ドライバーの取得で外へ出る。練習サイトでも設定が要る点に注意。")
    A("#")
    A("# ProxyAuto = True（既定）… 実行のたびに Windows のプロキシ設定を読んで決める。")
    A("#   設定がオンならそのプロキシ（ProxyServer）を使い、オフなら直結にする。")
    A("#   社内ではプロキシ、テレワークでは直結、のように場所で切り替わる PC でも")
    A("#   書き換えずに動く。このとき下の UseProxy / ProxyAddr は上書きされる。")
    A("#   ただし Windows の設定が読めないときと、通信の種類ごとに分けた書き方")
    A("#   （http=…;https=…）のときは自動をあきらめ、下の手の設定を使う。")
    A("#   どちらになったかは pad_progress.log に 1 行残る。")
    A("# ProxyAuto = False … 下の UseProxy / ProxyAddr をそのまま使う。")
    A(f"SET ProxyAuto TO {'True' if proxy_auto else 'False'}")
    if proxy:
        A("# UseProxy を False にすると直結（練習サイト用）に戻る。")
        A("SET UseProxy TO True")
        A(f"SET ProxyAddr TO {_robin_str(proxy)}")
    else:
        A("# 使う場合: UseProxy を True にし、ProxyAddr にプロキシの host:port を書く。")
        A("SET UseProxy TO False")
        A("SET ProxyAddr TO $'''proxy.example.com:8080'''")
    A("")
    A("# --- ブラウザー：edge か chrome。ここ 1 行だけ直せば切り替わる ---")
    A("# 対象サイトがブラウザー判定で表示を変える場合や、片方で不具合が出たときに使う。")
    A("# 下の BrowserName（WebDriver への指定）とドライバーのプロセス名も自動で追従する。")
    A(f"SET Browser TO {_robin_str(browser)}")
    A("SET BrowserName TO $'''MicrosoftEdge'''")
    A("SET DriverProc TO $'''msedgedriver'''")
    A("IF Browser = $'''chrome''' THEN")
    A("    SET BrowserName TO $'''chrome'''")
    A("    SET DriverProc TO $'''chromedriver'''")
    A("END")
    A("")
    A("# --- フォルダ・ファイル：配布時に触るのはこの BaseDir だけにする ---")
    A(f"SET BaseDir TO {_robin_str(out_dir)}")
    A("# ※ BaseDir の末尾に \\ を付けないこと（%BaseDir%\\file.png が二重になる）")
    A("")
    A("# --- 運用スイッチ ---")
    A("# まず 1 にして 1 件だけ流し、画面と結果を目で確認してから増やす")
    A(f"SET MaxItems TO {max_items}")
    A("# 要素が見つかるまで待つ上限（秒）。クリックで画面が切り替わる途中は次の")
    A("# 要素がまだ無いので、1 秒おきに探し直す。見つかればすぐ次へ進む。")
    A("# 遅いサイトで「要素が見つかりません」が続くときは増やす。")
    A(f"SET StepWait TO {site['stepWait']}")
    A("# 起動したブラウザーとドライバーの種類・バージョンをダイアログで出す")
    A("# False にしてもログ（pad_progress.log）には必ず 1 行残る。")
    A("# False でも、バージョンが合わないときと、取得・起動に失敗したときは必ず出る")
    A(f"SET ShowDriverInfo TO {'True' if show_driver_info else 'False'}")
    A("# 失敗・未実行の件だけを流し直すか。流し始めに、前回の結果を見てダイアログで聞く")
    A("SET RetryMode TO False")
    A("")
    # ファイル名はブラウザーで決まる。置き場所（フォルダ）は両方で共通。
    _edge = _robin_under_base(drv_dir + "\\msedgedriver.exe", out_dir)
    _chrome = _robin_under_base(drv_dir + "\\chromedriver.exe", out_dir)
    A(f"SET EdgeDriverExe TO {_edge}")
    A(f"SET ChromeDriverExe TO {_chrome}")
    A("SET DriverExe TO EdgeDriverExe")
    A(f"IF Browser = {_robin_str('chrome')} THEN")
    A("    SET DriverExe TO ChromeDriverExe")
    A("END")
    A("SET DriverUrl TO $'''http://127.0.0.1:9515'''")
    if details_from_result:
        A("# --- 明細の読み込み元 ---")
        A("# **前のフロー（登録側）の結果 CSV を明細として読む。**")
        A("# 登録側が記録した番号（要求 ID など）を、そのまま使うため。")
        A(f"#   前のフローの結果  {src_res}  … 要求 ID などの列つき")
        A(f"#   このフローの結果  {own_res}  … こちらの結果はここへ")
        A("# 同じファイルを読みながら書くと壊れるので、出力先を分けてある。")
        A("SET FromResult TO True")
        A(f"SET DetailsFile TO {_robin_str('%BaseDir%' + chr(92) + src_res)}")
    else:
        A(f"SET DetailsFile TO {_robin_under_base(details_path, out_dir)}")
    A("# このフローの結果 CSV。フローごとに名前を分けると、別のフローを流しても上書きされない")
    A(f"SET ResultFile TO {_robin_str('%BaseDir%' + chr(92) + own_res)}")
    A("# 流している最中の印（1 件ごとに「実行中,ID」、終われば「完了」）。PAD ごと止まったとき、次に流すと分かる")
    A(f"SET RunMark TO {_robin_str('%BaseDir%' + chr(92) + run_mark_name(own_res))}")
    if xlsx:
        A("# 明細は Excel。「明細」シートの 1 行目を列名として読む")
        A("SET DetailsXlsx TO True")
    if carry:
        A("# 結果 CSV のいちばん右に引き継ぐ明細の列（次のフローが結果 CSV を明細にするとき使う）。")
        A("# ここは記録用。変えるときは変換器の「結果 CSV に引き継ぐ明細の列」で変換し直す")
        A(f"SET CarryCols TO {_robin_str(','.join(carry))}")
    A("SET LogFile TO $'''%BaseDir%\\\\pad_progress.log'''")
    A("# ブラウザーのウィンドウサイズ。**エビデンスに写る範囲はここで決まる。**")
    A("# 複数の PC に配布する場合は、一番小さい画面に収まる値にそろえること。")
    A("# FullShot が True なら縦長のページも 1 枚に収まるので、縦を小さめに")
    A("# そろえてもエビデンスは切れない。")
    A(f"SET WinW TO {win_w}")
    A(f"SET WinH TO {win_h}")
    A("# エビデンスをページ全体で撮るか。True なら、画面に入りきらない縦長・横長の")
    A("# ページも 1 枚に収める。False なら見えている範囲だけ。")
    A("SET FullShot TO True")
    A("SET ShotDir TO $'''%BaseDir%'''")
    A("# エビデンスのファイル名。差し込みは @ID@（ID列）/ @KEY@（業務キー）/")
    A("# @STAMP@（日時 yyyyMMdd_HHmmss）、@列名@（明細のその列。例 @プロジェクト番号@）。")
    A("# 1 件ごとにその行の値へ置き換わる。")
    A(f"SET ShotNameFmt TO {_robin_str(shot_fmt(shot_name))}")
    A("# ダウンロードの受け取り先。落ちてきたファイルはここで名前を付け替える。")
    A(f"SET DlDir TO {_robin_str(_dl_dir)}")
    A("# 同じパスを JSON に入れる用。区切り文字を重ねてある。")
    A("# %BaseDir% から組み立てると、展開後の C:" + chr(92) + "temp が JSON の中で")
    A("# エスケープとして読まれてしまう（" + chr(92) + "t がタブになる）ので、ここは直接書く。")
    A("# 上の DlDir と対になっている。片方だけ直すと食い違うので、")
    A("# 変えるときは変換器の「ダウンロード保存先」で指定し直すのが確実。")
    A(f"SET DlDirJson TO {_robin_str(_dl_json)}")
    if share:
        A("# 共有フォルダ（Box Drive・OneDrive・ファイルサーバーなど、パソコンからフォルダとして")
        A("# 見える場所）にもコピーする。ShareRoot はこの PC での置き場所で、先頭の ~ は")
        A("# ユーザーのフォルダ（C:" + chr(92) + "Users" + chr(92) + "社員番号）になる。ShareFmt はその下のフォルダで、")
        A("# @列名@ はその件の明細の値になる。フォルダは作らない（無ければ「置けませんでした」と残す）")
        A(f"SET ShareRoot TO {_robin_str(share_root or '')}")
        A(f"SET ShareFmt TO {_robin_str(shot_fmt(share['folder']))}")
        L.extend(_robin_share_vars(share["wait"], share["tries"], own_res))
    A("")
    A("# --- ドライバーの入手方法 ---")
    A("# AutoDriver = True なら、入っているブラウザーに合わせて自動で取ってくる。")
    A("# ブラウザーが更新されても入れ替えが要らない。")
    A("#")
    A("# DriverSource = direct  … ベンダーのサイトから直接取る（推奨）。")
    A("#   使うのは curl.exe / tar.exe / powershell.exe だけで、どれも Windows に")
    A("#   最初から入っている Microsoft 署名済みの実行ファイル。持ち込みの exe を")
    A("#   実行できない環境でも動く。落ちてくるドライバーもベンダー署名付き。")
    A("# DriverSource = manager … Selenium Manager に任せる。")
    A("#   selenium-manager-windows.exe を BaseDir に置いておく必要がある。取得元:")
    A("#   https://github.com/SeleniumHQ/selenium_manager_artifacts/releases")
    A("#   ※ 署名の無い実行ファイルを止める環境では、これ自体が起動できない。")
    A("#")
    A("# AutoDriver = False … 下の固定パスを使う。ブラウザー更新時は手で入れ替える。")
    A(f"SET AutoDriver TO {'True' if auto_driver else 'False'}")
    A(f"SET DriverSource TO {_robin_str('direct')}")
    A("SET SmExe TO $'''selenium-manager-windows.exe'''")
    A("")
    A("# AutoDriver = False のときに使う固定パス。Browser に追従させるため、")
    A("# edge / chrome それぞれの既定を持ち、下の IF で切り替える。")
    A("# ドライバーの置き場所を変えるときは、上の SET EdgeDriverExe / ChromeDriverExe を直す。")
    A("# --- 要素操作の共通 JavaScript ---")
    A("# PAD は長すぎる 1 行を貼り付けても黙って無視するため、短い行に分けて継ぎ足す。")
    A("# （%JsAct% は直前までの内容。順番どおりに貼ること）")
    for line in _robin_js_chunks(js_one):
        A(line)
    if any(_xframe_of(s) and _frame_host(s) for s in loop_steps):
        A("# 埋め込み画面（iframe）を、読み込んだ先のサイト名で探す JavaScript（同じく継ぎ足す）")
        for line in _robin_js_chunks(FRAME_FIND_JS, var="FrameFindJs"):
            A(line)
    A("# ※ 継ぎ足しがうまくいかない場合は、共通 JavaScript（変換器のコピー機能、または")
    A("#   Python 版が同時に出力する .jsact ファイル）の中身を「変数の設定」アクション")
    A("#   （変数名 JsAct）の値の欄に手で貼り付けてもよい。")
    A("")
    A("")
    A("# --- バージョン比較用の JavaScript ---")
    A("# ブラウザーとドライバーのメジャーバージョン（最初のドット手前）を取り出して比べる。")
    A("# Chrome/Edge はビルド番号まで一致するとは限らず、合わせるのはメジャーだけでよい。")
    A("# 文字列リテラルはバッククォートを使う（JSON にも Robin にもそのまま置ける）。")
    _jsver = ("var b = String(arguments[0]).split(`.`)[0]; "
              "var d = String(arguments[1]).split(`.`)[0]; "
              "return { ok: true, bMajor: b, dMajor: d, match: (b === d) };")
    A(f"SET JsVer TO {_robin_str(_jsver)}")
    A("# 途中で中止するかどうかの目印（ドライバー取得やログインの失敗で True になる）")
    A("SET Halt TO False")
    A("# 中止した理由。最後のダイアログとログにそのまま出すので、")
    A("# Halt を立てる箇所では必ずこれも設定すること。")
    A(f"SET HaltReason TO {_robin_str('')}")
    A("# セッションを張れたか。後片付けで DELETE を投げてよいかの判定に使う。")
    A("SET SessionOk TO False")
    A("")
    A("# --- 実行開始をログに残す ---")
    A("# ここは中止しても必ず通る。ループの中だけで書くと、起点に着けずに")
    A("# 中止したとき「ログを確認してください」と案内しながらログが空になる。")
    _hdr = _robin_str("===== 実行開始 上限%MaxItems%件 RetryMode=%RetryMode% "
                      "Browser=%Browser% =====")
    A(f"File.WriteText File: LogFile TextToWrite: {_hdr} "
      f"AppendNewLine: True IfFileExists: File.IfFileExists.Append Encoding: File.FileEncoding.UTF8")
    A("")
    if share:
        L.extend(_robin_share_start(""))
        A("IF Halt = False THEN")
        L.extend(_robin_share_pending_head("    "))
        A("END")
        A("")
    L.extend(_robin_retry_ask(id_col, caps, own_res))
    A("")
    # 明細の読み込み（と列の点検）。共有フォルダを流し始めに確かめるときは、ブラウザーを開く前に読む
    _csv_read = ("File.ReadFromCSVFile.ReadCSV CSVFile: DetailsFile "
                 "Encoding: File.CSVEncoding.UTF8 TrimFields: True "
                 "FirstLineContainsColumnNames: True "
                 "ColumnsSeparator: File.CSVColumnsSeparator.Comma CSVTable=> Rows")
    _read_blk = ["# ================= 明細（CSV）を読み込む =================", "IF Halt = False THEN"]
    if xlsx:
        # 読めなかったら Halt
        _read_blk += _robin_read_xlsx("    ", _csv_read)
    else:
        _read_blk.append("    " + _csv_read)
        # 足りなければ Halt。結果 CSV を書き始める前に閉じる（前の結果を空で上書きしない）
        _read_blk += _robin_check_columns(cols, details_from_result, "    ")
    _read_blk.append("END")
    precheck = bool(share and share["check"])
    if precheck:
        L.extend(_read_blk)
        L.extend(_robin_share_precheck(share["folder"], cols, details_from_result,
                                       "Col2" if len(key_cols) > 1 else _robin_str(""), xlsx))
        A("")
    _emit_proxy_auto(A)
    A("# ドライバーをどう用意したか。ログとダイアログに出す。")
    _fx = _robin_str("固定パス（AutoDriver=False のためブラウザー更新時は手動で入れ替え）")
    A(f"SET DriverSrc TO {_fx}")
    A(f"SET SmMsg TO {_robin_str('')}")
    A("")
    A("# ---------- ベンダーから直接取ってくる（DriverSource = direct）----------")
    A("# 版ごとのフォルダに入れる。ブラウザーが更新されると版が変わり、")
    A("# フォルダ名も変わるので自動的に取り直しになる。中身を比べる必要がない。")
    A("IF AutoDriver THEN")
    A(f"IF DriverSource = {_robin_str('direct')} THEN")
    A("    # 入っているブラウザーの版をレジストリから読む。")
    A("    # [Console]::Write は改行を付けないので、そのまま URL に埋め込める。")
    A("    # [char]46 は「.」。引用符を書かずに済ませるための書き方。")
    A(f"    SET VerCmd TO {_robin_str(_EDGE_VER_CMD)}")
    A(f"    IF Browser = {_robin_str('chrome')} THEN")
    A(f"        SET VerCmd TO {_robin_str(_CHROME_VER_CMD)}")
    A("    END")
    A(_dos("VerCmd", "BrowserKey", "VerErr", "VerExit", 120, "    "))
    A(f"    IF BrowserKey = {_robin_str('')} THEN")
    A("        SET Halt TO True")
    A(f"        SET HaltReason TO {_robin_str('レジストリからブラウザーの版を読めませんでした')}")
    A("    END")
    A("")
    A("    # Edge は入っている版の zip がそのまま用意されている。Chrome は版ぴったりの")
    A("    # ドライバーが無いことが多いので、メジャー番号でその世代の最新版を問い合わせる。")
    A("    SET DrvVer TO BrowserKey")
    A("    IF Halt = False THEN")
    A(f"        IF Browser = {_robin_str('chrome')} THEN")
    A("            SET RelUrl TO $'''https://googlechromelabs.github.io/chrome-for-testing/LATEST_RELEASE_%BrowserKey%'''")
    A("            SET VerFile TO $'''%BaseDir%\\\\drvver.txt'''")
    A("            SET RelCmd TO $'''curl.exe -f -L -sS -o \"%VerFile%\" %RelUrl%'''")
    A("            IF UseProxy THEN")
    A("                SET RelCmd TO $'''curl.exe -f -L -sS -x %ProxyAddr% -o \"%VerFile%\" %RelUrl%'''")
    A("            END")
    A(_dos("RelCmd", "RelOut", "RelErr", "RelExit", 300, "            "))
    A("            SET ReadCmd TO $'''powershell -NoProfile -Command [Console]::Write((Get-Content -Raw %VerFile%).Trim())'''")
    A(_dos("ReadCmd", "DrvVer", "ReadErr", "ReadExit", 120, "            "))
    A(f"            IF DrvVer = {_robin_str('')} THEN")
    A("                SET Halt TO True")
    _rmsg = _robin_str(
        "ドライバーの版を問い合わせられませんでした"
        "（curl=%RelExit% / %RelErr%）。UseProxy の設定を確認してください")
    A(f"                SET HaltReason TO {_rmsg}")
    A("            END")
    A("        END")
    A("    END")
    A("")
    A("    IF Halt = False THEN")
    A("        Folder.Create FolderPath: BaseDir FolderName: $'''driver''' Folder=> DrvRoot")
    A("        Folder.Create FolderPath: $'''%BaseDir%\\\\driver''' FolderName: DrvVer Folder=> DrvDirObj")
    A("        SET DrvDir TO $'''%BaseDir%\\\\driver\\\\%DrvVer%'''")
    A("        # Edge の zip は exe が直下、Chrome は chromedriver-win64 の下に入る")
    A("        SET DrvHome TO DrvDir")
    A("        SET DrvExeName TO $'''msedgedriver.exe'''")
    A("        SET ZipUrl TO $'''https://msedgedriver.microsoft.com/%DrvVer%/edgedriver_win64.zip'''")
    A(f"        IF Browser = {_robin_str('chrome')} THEN")
    A("            SET DrvHome TO $'''%DrvDir%\\\\chromedriver-win64'''")
    A("            SET DrvExeName TO $'''chromedriver.exe'''")
    A("            SET ZipUrl TO $'''https://storage.googleapis.com/chrome-for-testing-public/%DrvVer%/win64/chromedriver-win64.zip'''")
    A("            # Chrome の zip は chromedriver-win64 の下に展開される。")
    A("            # 先に作っておく。Folder.GetFiles はフォルダが無いとエラーで止まり、")
    A("            # 展開前の存在確認ができない（Edge は DrvDir がそのまま使えるので通る）。")
    A("            Folder.Create FolderPath: DrvDir "
      "FolderName: $'''chromedriver-win64''' Folder=> DrvHomeObj")
    A("        END")
    A("        SET ZipPath TO $'''%DrvDir%\\\\driver.zip'''")
    A("        " + _folder_get("DrvHome", "DrvExeName", "HaveDrv"))
    A("        IF HaveDrv.Count = 0 THEN")
    A("            # -f を付けないと 404 でも curl は成功を返し、エラーページを zip として")
    A("            # 保存してしまう。その先の tar が失敗して原因が読めなくなる。")
    A("            SET DlCmd TO $'''curl.exe -f -L -sS -o \"%ZipPath%\" %ZipUrl%'''")
    A("            IF UseProxy THEN")
    A("                SET DlCmd TO $'''curl.exe -f -L -sS -x %ProxyAddr% -o \"%ZipPath%\" %ZipUrl%'''")
    A("            END")
    A(_dos("DlCmd", "DlOut", "DlErr", "DlExit", 600, "            "))
    A("            IF DlExit <> 0 THEN")
    A("                SET Halt TO True")
    A("                SET HaltReason TO $'''ドライバーを取得できませんでした（curl の終了コード %DlExit%）'''")
    A("            END")
    A("            IF Halt = False THEN")
    A("                SET UnzipCmd TO $'''tar.exe -xf \"%ZipPath%\" -C \"%DrvDir%\"'''")
    A(_dos("UnzipCmd", "UzOut", "UzErr", "UzExit", 300, "                "))
    A("                # 展開できたら zip は要らない。20MB 前後あるので残さない。")
    A("                # 失敗したときは残す。手で開いて中身を確かめられる。")
    A("                IF UzExit = 0 THEN")
    A("                    File.Delete Files: ZipPath")
    A("                END")
    A("            END")
    A("        END")
    A("    END")
    A("")
    A("    IF Halt = False THEN")
    A("        " + _folder_get("DrvHome", "DrvExeName", "HaveDrv2"))
    A("        IF HaveDrv2.Count = 0 THEN")
    A("            SET Halt TO True")
    A("            SET HaltReason TO $'''ドライバーを展開できませんでした（tar の終了コード %UzExit%）'''")
    A("        END")
    A("    END")
    A("    IF Halt = False THEN")
    A("        SET DriverExe TO $'''%DrvHome%\\\\%DrvExeName%'''")
    A(f"        SET DriverSrc TO {_robin_str('ベンダーから直接取得（%DrvVer% / 版ごとのフォルダに保管）')}")
    A("    END")
    A("END")
    A("END")
    A("")
    A("# ---------- Selenium Manager に任せる（DriverSource = manager）----------")
    A("# 設定は冒頭の AutoDriver / SmExe。取得できたらそのパスで DriverExe を上書きする。")
    A("IF AutoDriver THEN")
    A(f"IF DriverSource = {_robin_str('manager')} THEN")
    A("    SET SmArgs TO $'''%SmExe% --browser %Browser% --browser-version stable "
      "--output json'''")
    A("    IF UseProxy THEN")
    A("        SET SmArgs TO $'''%SmArgs% --proxy %ProxyAddr%'''")
    A("    END")
    A("    Scripting.RunDOSCommand.RunDOSCommandAndFailOnTimeout "
      "DOSCommandOrApplication: SmArgs WorkingDirectory: BaseDir Timeout: 300 "
      "StandardOutput=> SmOutput StandardError=> SmError ExitCode=> SmExit")
    A("    # 終了コードを先に見る。exe が起動できないと出力が空になり、そのまま")
    A("    # JSON に変換しようとして「CustomObject が取れません」という、原因の")
    A("    # 分からないエラーになる。")
    A("    IF SmExit <> 0 THEN")
    A("        SET Halt TO True")
    A(f"        SET HaltReason TO {_robin_str('Selenium Manager を実行できませんでした')}")
    A("        Display.ShowMessageDialog.ShowMessage Title: "
      + _robin_str("Selenium Manager を実行できません")
      + " Message: SmError Icon: Display.Icon.Warning Buttons: Display.Buttons.OK "
        "DefaultButton: Display.DefaultButton.Button1 IsTopMost: True "
        "ButtonPressed=> SmBtn2")
    A("    END")
    A("    IF Halt = False THEN")
    A("    Variables.ConvertJsonToCustomObject Json: SmOutput CustomObject=> SmObj")
    A("    IF SmObj['result']['code'] = 0 THEN")
    A("        SET DriverExe TO SmObj['result']['driver_path']")
    _sm = _robin_str("Selenium Manager（ブラウザーのバージョンに合わせて自動取得）")
    A(f"        SET DriverSrc TO {_sm}")
    A("        SET SmMsg TO SmObj['result']['message']")
    A("    END")
    A("    IF SmObj['result']['code'] <> 0 THEN")
    A("        SET Halt TO True")
    A(f"        SET HaltReason TO "
      f"{_robin_str('ドライバーの取得に失敗しました（Selenium Manager）')}")
    A("        Display.ShowMessageDialog.ShowMessage Title: $'''ドライバー取得に失敗''' "
      "Message: SmOutput Icon: Display.Icon.Information Buttons: Display.Buttons.OK "
      "DefaultButton: Display.DefaultButton.Button1 IsTopMost: True "
      "ButtonPressed=> SmBtn")
    A("    END")
    A("    END")
    A("END")
    A("END")
    A("")
    A("# ここから先はドライバーが要る。取得に失敗していたら入らない。")
    A("# 入ってしまうと更新前の古いドライバーで起動し、")
    A("#「sessionId がありません」という無関係なエラーに化ける。")
    A("IF Halt = False THEN")
    A("# --- 古いドライバーが残っていたら終了する ---")
    A("# 前回の実行が異常終了すると、ドライバーがポート 9515 を掴んだまま残り、")
    A("# 新しいドライバーが起動できない（古い方が応答してしまう）。")
    A("# 別のブラウザーのフローを続けて動かす場合もポートを奪い合うため、両方を終了させる。")
    A("System.TerminateProcess.TerminateProcessByName ProcessName: $'''msedgedriver'''")
    A("System.TerminateProcess.TerminateProcessByName ProcessName: $'''chromedriver'''")
    A("WAIT 1")
    A("")
    A("# --- WebDriver を起動 ---")
    A("System.RunApplication.RunApplication ApplicationPath: DriverExe "
      "CommandLineArguments: $'''--port=9515''' WindowStyle: System.ProcessWindowStyle.Hidden "
      "ProcessId=> DriverPid")
    A("WAIT 3")
    A("")
    A("# --- セッション開始（ブラウザ起動）---")
    A("# ブラウザーは冒頭の Browser、プロキシの有無は UseProxy で切り替わる。")
    A("# 組み合わせが増えるので、本文は前から継ぎ足して組み立てる。")
    A("SET SessionBody TO $'''{\"capabilities\": {\"alwaysMatch\": "
      "{\"browserName\": \"%BrowserName%\"'''")
    A("IF UseProxy THEN")
    A("    SET SessionBody TO $'''%SessionBody%, \"proxy\": {\"proxyType\": \"manual\", "
      "\"httpProxy\": \"%ProxyAddr%\", \"sslProxy\": \"%ProxyAddr%\"}'''")
    A("END")
    A("# ダウンロードの受け取り方。ブラウザーは素のプロファイルなので、")
    A("# ここで指定しないと既定のダウンロードフォルダに落ち、確認も出る。")
    A("#   default_directory      … 保存先。JSON の中の Windows パスは \\ を 4 本")
    A("#   prompt_for_download    … 保存ダイアログを出さない")
    A("#   always_open_pdf_externally … PDF をビューアで開かずファイルとして落とす")
    A("#   automatic_downloads: 1 … 「複数ファイルのダウンロードを許可しますか」を出さない")
    A("SET PrefKey TO $'''ms:edgeOptions'''")
    A(f"IF Browser = {_robin_str('chrome')} THEN")
    A("    SET PrefKey TO $'''goog:chromeOptions'''")
    A("END")
    A('SET SessionBody TO $' + Q_ + '%SessionBody%, "%PrefKey%": '
      '{"prefs": {"download.default_directory": "%DlDirJson%"' + Q_)
    A('SET SessionBody TO $' + Q_ + '%SessionBody%'
      ', "download.prompt_for_download": false'
      ', "plugins.always_open_pdf_externally": true' + Q_)
    A('SET SessionBody TO $' + Q_ + '%SessionBody%, "profile": '
      '{"default_content_setting_values": {"automatic_downloads": 1}}}' + Q_)
    A("# 開くページが file: のとき（練習サイトをファイルのまま開くとき）だけ、ファイルどうしの")
    A("# 行き来を許して起動する。許さないと、フレームに分かれた画面（練習サイト EDI1）で")
    A("# フレームの中を触れず、メニューの「検収照会」が見つからない。https の実サイトでは付けない。")
    A("# TargetUrl を PAD で書き換えて練習と実サイトを切り替えても効くように、流すときに判定する")
    A("SET FileArgs TO $''''''")
    A("Text.Replace.ReplaceText Text: TargetUrl TextToFind: $'''file:''' IgnoreCase: False "
      "ReplaceWith: $'''%''%''' ActivateEscapeSequences: False "
      "ComparisonType: Text.TextComparisonType.Ordinal Result=> UrlNoFile")
    A("IF UrlNoFile <> TargetUrl THEN")
    A('    SET FileArgs TO $' + Q_ + ', "args": ["--allow-file-access-from-files"]' + Q_)
    A("END")
    A("SET SessionBody TO $'''%SessionBody%%FileArgs%}'''")
    A("SET SessionBody TO $'''%SessionBody%}}}'''")
    A("SET AppJson TO $'''application/json'''")
    A("SET NewUrl TO $'''%DriverUrl%/session'''")
    A(_web("NewUrl", "Post", "SessionBody", "SessionResp", "SessionStatus"))
    A("# ↓ 「sessionId がありません」と出たらこの行を有効にして生の応答を確認する")
    A("# Display.ShowMessageDialog.ShowMessage Title: $\'\'\'WebDriver 応答\'\'\' "
      "Message: SessionResp Icon: Display.Icon.Information Buttons: Display.Buttons.OK "
      "DefaultButton: Display.DefaultButton.Button1 IsTopMost: True ButtonPressed=> BtnDbg")
    A("# セッションが作れたかを応答コードで判定する。ここを見ないと、失敗応答")
    A("#（value の中身が error/message に入れ替わる）をそのまま読みに行って")
    A("#「sessionId がありません」という、原因の分からないエラーになる。")
    A("IF SessionStatus <> 200 THEN")
    A("    SET Halt TO True")
    _sr = _robin_str("WebDriver のセッションを作成できませんでした"
                     "（ブラウザーとドライバーの不一致など）")
    A(f"    SET HaltReason TO {_sr}")
    A(f"    Display.ShowMessageDialog.ShowMessage Title: {_robin_str('セッション作成に失敗')} "
      "Message: SessionResp Icon: Display.Icon.Warning Buttons: Display.Buttons.OK "
      "DefaultButton: Display.DefaultButton.Button1 IsTopMost: True ButtonPressed=> SessBtn")
    A("END")
    A("END")
    A("")
    A("IF Halt = False THEN")
    A("Variables.ConvertJsonToCustomObject Json: SessionResp CustomObject=> SessionObj")
    A("# カスタムオブジェクトはブラケット記法で参照する。ドット記法は使えない。")
    A("SET SessionId TO SessionObj['value']['sessionId']")
    A("SET SessionOk TO True")
    A("# 以降で使い回す URL を組み立てておく（1 行を短く保つため）")
    A("SET ExecUrl TO $'''%DriverUrl%/session/%SessionId%/execute/sync'''")
    if uses_xframe:
        A("# 埋め込み画面（別のサイト）の中へ切り替える命令")
        A("SET FrameUrl TO $'''%DriverUrl%/session/%SessionId%/frame'''")
    if xhosts:
        A("# ブラウザーの「戻る」（開き直した埋め込み画面から元の画面へ戻る）")
        A("SET BackUrl TO $'''%DriverUrl%/session/%SessionId%/back'''")
    if uses_press:
        A("# キーの操作を本物のキー入力として送る命令")
        A("SET ActionsUrl TO $'''%DriverUrl%/session/%SessionId%/actions'''")
    A("SET GoUrl TO $'''%DriverUrl%/session/%SessionId%/url'''")
    A("SET RectUrl TO $'''%DriverUrl%/session/%SessionId%/window/rect'''")
    A("SET ShotUrl TO $'''%DriverUrl%/session/%SessionId%/screenshot'''")
    A("# ページ全体を 1 枚に撮るための口。W3C 標準の外にある Chrome / Edge 独自の")
    A("# 命令で、見えていない部分まで含めて撮れる。")
    A("SET CdpUrl TO $'''%DriverUrl%/session/%SessionId%/chromium/send_command_and_get_result'''")
    A("SET QuitUrl TO $'''%DriverUrl%/session/%SessionId%'''")
    A("")
    A("# --- 起動したブラウザーとドライバーを確認する ---")
    A("# 値はセッションの応答（capabilities）から取る。実際に動いているものが出る。")
    A("SET BrowserVer TO SessionObj['value']['capabilities']['browserVersion']")
    A("# 起動したのが要求どおりのブラウザーかを先に確かめる。ドライバーは取り違えても")
    A("# セッションを張ってしまうことがあり、そのときは空白のウィンドウが出るだけで")
    A("# 気づけない。ここで止めないと、続く capabilities の参照キーも食い違う。")
    A("SET RealBrowser TO SessionObj['value']['capabilities']['browserName']")
    A("IF RealBrowser <> BrowserName THEN")
    A("    SET Halt TO True")
    _bm = _robin_str("要求したブラウザー(%BrowserName%)と実際に起動したブラウザー"
                     "(%RealBrowser%)が違います。ドライバーの取り違えです")
    A(f"    SET HaltReason TO {_bm}")
    A(f"    Display.ShowMessageDialog.ShowMessage Title: "
      f"{_robin_str('ブラウザーの取り違え')} Message: HaltReason "
      "Icon: Display.Icon.Warning Buttons: Display.Buttons.OK "
      "DefaultButton: Display.DefaultButton.Button1 IsTopMost: True ButtonPressed=> MixBtn")
    A("END")
    A("")
    A("IF Halt = False THEN")
    A(f"SET DriverVer TO {_robin_str('(不明)')}")
    A(f"IF Browser = {_robin_str('chrome')} THEN")
    A("    SET DriverVer TO "
      "SessionObj['value']['capabilities']['chrome']['chromedriverVersion']")
    A("END")
    A(f"IF Browser = {_robin_str('edge')} THEN")
    A("    SET DriverVer TO "
      "SessionObj['value']['capabilities']['msedge']['msedgedriverVersion']")
    A("END")
    A("# メジャーバージョンの比較はページ側の JavaScript にやらせる。")
    A("# PAD のテキスト分割アクションを増やさずに済み、貼り付け事故の余地が減る。")
    A("SET VerBody TO $'''{\"script\": \"%JsVer%\", "
      "\"args\": [\"%BrowserVer%\", \"%DriverVer%\"]}'''")
    A(_web("ExecUrl", "Post", "VerBody", "VerResp", "VerStatus"))
    A("Variables.ConvertJsonToCustomObject Json: VerResp CustomObject=> VerObj")
    A(f"SET VerJudge TO {_robin_str('不一致（ブラウザー更新の可能性あり）')}")
    A("IF VerObj['value']['match'] = True THEN")
    A(f"    SET VerJudge TO {_robin_str('一致')}")
    A("END")
    A("# 合わないときは、ShowDriverInfo が False でも必ず出す（気づかないまま進まないように）")
    A(f"IF VerJudge <> {_robin_str('一致')} THEN")
    A("    SET ShowDriverInfo TO True")
    A("END")
    _di = _robin_str("ブラウザー=%Browser% %BrowserVer% / WebDriver=%DriverProc% "
                     "%DriverVer% / メジャー判定=%VerJudge% / 取得方法=%DriverSrc% / "
                     "パス=%DriverExe%")
    A(f"SET DriverInfo TO {_di}")
    A(f"File.WriteText File: LogFile "
      f"TextToWrite: {_robin_str('[ドライバー] %DriverInfo%')} "
      f"AppendNewLine: True IfFileExists: File.IfFileExists.Append Encoding: File.FileEncoding.UTF8")
    A("# ダイアログにだけ補足を足す。ここはページを開く前なのでブラウザーは白紙で、")
    A("# 初めて見た人が異常だと思いやすい。ログ側は 1 行を短く保つため足さない。")
    _note = _robin_str("%DriverInfo%  ※この時点ではまだページを開いていません"
                       "（白紙で正常）。OK を押すとページを開きます。")
    A(f"SET DriverInfoMsg TO {_note}")
    A("IF ShowDriverInfo THEN")
    A(f"    Display.ShowMessageDialog.ShowMessage Title: {_robin_str('ドライバー確認')} "
      "Message: DriverInfoMsg Icon: Display.Icon.Information Buttons: Display.Buttons.OK "
      "DefaultButton: Display.DefaultButton.Button1 IsTopMost: True ButtonPressed=> DrvBtn")
    A("END")
    A("END")
    A("")

    A("END")
    # ---- setup ----
    A("# ================= セットアップ（最初に 1 回）=================")
    A("# セッションが張れていなければ、以降の URL 変数が存在しないので入らない。")
    A("IF Halt = False THEN")
    A("SET RowError TO $''''''")
    # 手動ログイン方式。パスワードは PAD が一度も受け取らない。
    # ただし「起点画面まで進む」のは機械にやらせる。ログイン直後から録画を
    # 始めてもらえば、録画にはメニュー移動だけが入り、資格情報は現れない。
    # 起点が分かりにくいサイトでは、人に「起点まで進んでください」と言うより
    # 機械が辿るほうが確実で、説明も要らない。
    if not any(st.get("type") == "setViewport" for st in setup):
        # バッチ定義にウィンドウサイズの手順が無くても、変換器の指定（WinW / WinH）を当てる。
        # 当てないとブラウザーの初期の狭い大きさで開き、Salesforce は検索欄をたたんで
        # アイコンだけにする（実機で、検索の入力画面が開かず待ち続けた）
        A("# ウィンドウサイズを当てる（バッチ定義に手順が無くても、冒頭の WinW / WinH で）")
        A("SET RectBody TO $'''{\"width\": %WinW%, \"height\": %WinH%}'''")
        A(_web("RectUrl", "Post", "RectBody", "RectResp", "RectStatus"))
    n = 0
    for st in setup:
        t_ = st.get("type")
        if t_ == "setViewport":
            n += 1
            A(f"# [{n}] ウィンドウサイズ（冒頭の WinW / WinH で決まる）")
            A("SET RectBody TO $'''{\"width\": %WinW%, \"height\": %WinH%}'''")
            A(_web("RectUrl", "Post", "RectBody", "RectResp", "RectStatus"))
            continue
        if t_ == "navigate":
            n += 1
            A(f"# [{n}] ページを開く（URL は冒頭の TargetUrl で設定）")
            A("SET UrlBody TO $'''{\"url\": \"%TargetUrl%\"}'''")
            A(_web("GoUrl", "Post", "UrlBody", "UrlResp", "UrlStatus"))
            A("WAIT 2")
            continue
    A("")
    A("# ---------- 手動ログイン ----------")
    A("# フローを止めて人がログインする。ここで止めるのはログインだけで、")
    A("# 起点画面までの移動は[OK]のあと機械が行う。")
    A("# PAD はパスワードを一度も受け取らないので、変数ペイン・実行ログ・")
    A("# エラーメッセージのどこにも残らない。生成物にも入らない。")
    A("# WebDriver は自分が起動したブラウザーしか操作できない。別に開いてある")
    A("# 普段のブラウザーでログインしても、フローはそのタブを見られない。")
    _lmsg = _robin_str(
        "ログインしたら[OK]。そのあと自動で起点画面まで進みます。"
        "ブラウザーは閉じないでください。")
    A("Display.ShowMessageDialog.ShowMessage Title: $\'\'\'手動ログイン\'\'\' "
      f"Message: {_lmsg} "
      "Icon: Display.Icon.Information Buttons: Display.Buttons.OKCancel "
      "DefaultButton: Display.DefaultButton.Button1 IsTopMost: True "
      "ButtonPressed=> LoginBtn")
    A(f"IF LoginBtn = {_robin_str('Cancel')} THEN")
    A("    SET Halt TO True")
    A(f"    SET HaltReason TO {_robin_str('手動ログインがキャンセルされました')}")
    A("END")
    A("")

    # ---- ログイン後、起点画面まで進む ----
    # 録画に残っているメニュー移動をそのまま再生する。失敗しても止めない。
    # 起点に着いたかどうかは、このあとの確認で見るので、ここで判定する必要はない。
    # 画面がすでに進んでいる場合に「見つかりません」で止めるほうが困る。
    # クリックだけを再生する。入力（change）は扱わない。
    # SECRET に置き換えていない録画では、入力値にパスワードがそのまま
    # 残っている。値を読まなければ、生成物に出る余地がない。
    # 起点までの移動は普通メニューのクリックだけで足りる。
    move = [st for st in setup if st.get("type") in ("click", "doubleClick")]

    def _emit_move(indent: str) -> None:
        """起点画面まで、録画に残っているメニュー移動を再生する。

        失敗しても止めない。すでに起点にいる場合はメニューが無くて空振りする
        だけで、それで構わない。着いたかどうかは直後の確認で見る。"""
        for st in move:
            _GEN["frame"] = _frame_of(st)
            cands = _candidates(st)
            if not _robin_filter_candidates(cands):
                continue
            for ln in _robin_act_best_effort(cands, "click", "", indent,
                                             f"click {cands[0]}", cols):
                A(ln)
        _GEN["frame"] = None

    A("")
    # ---- 起点画面の確認 ----
    # 手動ログイン運用では、人がどこまで進めて[OK]を押したかで結果が変わる。
    if first_target:
        A("# ---------- 起点画面かどうかを確認する ----------")
        A("# ループ最初の操作対象がこの画面にあるかを、クリックせずに調べる。")
        A("# 見つからなければ、その場で進めてもらって何度でも試せるようにする。")
        A("# 1 度きりで中止すると、画面を直してから実行し直すことになって手間が増える。")
        body_args = json.dumps([first_target, "find", ""], ensure_ascii=False)
        hint = origin_hint
        A("SET StartOk TO False")
        A("SET StartTry TO 0")
        A("LOOP WHILE StartOk = False")
        if move:
            A("    # ---------- 起点画面まで進む ----------")
            A("    # ログイン直後の画面から、繰り返しの起点までメニューを辿る。")
            A("    # 毎周やり直すのは、1 回目にログイン前の画面で空振りしても、")
            A("    # ログインしてから[OK]を押せばそのまま起点まで進めるようにするため。")
            A("    # すでに起点にいるときはメニューが無くて空振りするだけ。")
            _emit_move("    ")
            A("")
        A("    # 起点かどうかを調べる。移動で ActBody を使い回しているので、")
        A("    # ここで確認用の本文に入れ直す。")
        A(f"    SET ActBody TO $'''{{\"script\": \"%JsAct%\", \"args\": {body_args}}}'''")
        A("    " + _web("ExecUrl", "Post", "ActBody", "ActResp", "ActStatus"))
        A("    # 応答コードを先に見る。エラー応答には ok が無いので、そのまま")
        A("    # 読みに行くと「プロパティがありません」で止まる。")
        A("    IF ActStatus = 200 THEN")
        A("        Variables.ConvertJsonToCustomObject Json: ActResp CustomObject=> ActObj")
        A("        IF ActObj['value']['ok'] = True THEN")
        A("            SET StartOk TO True")
        A("        END")
        A("    END")
        A("    IF StartOk = False THEN")
        A("        SET StartTry TO StartTry + 1")
        # 1 回目はログイン前に押してしまった可能性が高い。そこを先に言う。
        # 2 回目以降は起点まで進んでいないほうが疑わしいので、目印だけ出す。
        _dlg = ("Icon: Display.Icon.Warning Buttons: Display.Buttons.OKCancel "
                "DefaultButton: Display.DefaultButton.Button1 IsTopMost: True "
                "ButtonPressed=> StartBtn")
        _msg1 = _robin_str(
            "ログインが済んでいなければ、ログインしてから[OK]。"
            "済んでいれば" + hint + "まで進めて[OK]。")
        _msg2 = _robin_str(
            "起点画面が出ていません。" + hint +
            "まで進めて[OK]。（%StartTry% 回目）")
        A("        IF StartTry = 1 THEN")
        A("            Display.ShowMessageDialog.ShowMessage Title: "
          + _robin_str("ログインは終わりましたか")
          + f" Message: {_msg1} {_dlg}")
        A("        END")
        A("        IF StartTry > 1 THEN")
        A("            Display.ShowMessageDialog.ShowMessage Title: "
          + _robin_str("起点画面ではありません")
          + f" Message: {_msg2} {_dlg}")
        A("        END")
        A(f"        IF StartBtn = {_robin_str('Cancel')} THEN")
        A("            SET Halt TO True")
        A(f"            SET HaltReason TO "
          f"{_robin_str('繰り返しの起点画面に到達できませんでした')}")
        A("            SET StartOk TO True")
        A("        END")
        A("    END")
        A("END")
        A("")

    A("# ---------- セットアップ失敗を検知して止める ----------")
    A("# ここで止めないと、ループ先頭で RowError がリセットされるため、")
    A("# 全件が「ステップ1で要素が見つかりません」という偽の失敗として記録される。")
    A("IF RowError <> $'''''' THEN")
    A("    SET Halt TO True")
    A("    SET HaltReason TO RowError")
    A("END")
    A("END")
    A("")

    # ---- 明細読み込み ----
    # SET の右辺で変数を参照するときは % で囲まない（%Col2% と書くと貼り付けが弾かれる）
    key_ref = "Col2" if len(key_cols) > 1 else "$''''''"
    A("# ダウンロードの受け取り先。すでにあってもエラーにはならない。")
    _dl_parent, _, _dl_leaf = _dl_dir.rstrip(chr(92)).rpartition(chr(92))
    A(f"Folder.Create FolderPath: {_robin_str(_dl_parent)} "
      f"FolderName: {_robin_str(_dl_leaf)} Folder=> DlDirObj")
    A("")
    if not precheck:
        L.extend(_read_blk)
    if wb:
        _wb_stem = details_path.replace(chr(92), "/").rstrip("/").split("/")[-1].rsplit(".", 1)[0] or "明細"
        L.extend(_robin_wb_setup(wb, xlsx, id_col, _wb_stem))
    A("IF Halt = False THEN")
    A("    # 結果 CSV は、そのまま明細として読み直せる列構成にする。")
    A("    # ID だけでなく業務キーも入れないと、再実行で対象を特定できない。")
    # 画面から読み取った値も列にする。次のバッチの明細としてそのまま渡せる。
    _cap_head = "".join("," + c for c in caps)
    A(f"    File.WriteText File: ResultFile "
      f"TextToWrite: $'''{id_col},{key_head},結果,理由,エビデンス,実行日時{_cap_head}{_carry_head}''' "
      f"AppendNewLine: True IfFileExists: File.IfFileExists.Overwrite Encoding: File.FileEncoding.UTF8")
    A("    SET OkCount TO 0")
    A("    SET NgCount TO 0")
    A("    SET SkipCount TO 0")
    A("    SET Attempted TO 0")
    if xlsx:
        A("    SET EmptyRun TO 0")
    A("    SET PrevFailed TO False")
    A("")

    # ---- ループ ----
    ind = "    "
    inner = "        "
    A(f"{ind}# ================= 明細ごとの繰り返し =================")
    A(f"{ind}LOOP FOREACH Row IN Rows")
    if wb:
        A(f"{inner}# 明細の何件目か（読み取った値を明細のその行に書き込むため。飛ばす行も数える）")
        A(f"{inner}SET DetRow TO DetRow + 1")
    A(f"{inner}# 明細の列を変数に取り出す（リテラル内に単引用符を入れないため）")
    A("@@COLVARS@@")
    A(f"{inner}SET RowId TO Col1")
    A(f"{inner}SET RowKey TO {key_ref}")
    A(f"{inner}SET RowError TO $''''''")
    if wb:
        A(f"{inner}SET WbNote TO $''''''")
    for _i in range(len(caps)):
        A(f"{inner}SET Cap{_i + 1} TO $''''''")
    A("")
    L.extend(_robin_retry_keep(id_col, caps, _carry_vals, inner, _cap_blank))
    A("")
    # 結果 CSV を明細にする場合も skip 列が無い。判定ごと出さない。
    # 「列が見つかりません」で止まり、原因が分かりにくいため。
    if details_from_result:
        A(f"{inner}# 明細が結果 CSV なので skip 列は無い。代わりに、前のフローで「成功」していない行は飛ばす。")
        A(f"{inner}# 前のフローでスキップ・失敗した行は、そこで取るはずだった値（要求ID など）が空のため。")
        A(f"{inner}# 空のまま進めると、関係ない行のリンクを拾っていた（実機の検収状況）")
        A(f"{inner}IF Row['結果'] <> $'''成功''' THEN")
        A(f"{inner}    SET SkipCount TO SkipCount + 1")
        A(f"{inner}    File.WriteText File: ResultFile "
          f"TextToWrite: $'''%RowId%,%RowKey%,スキップ,\"前のフローで成功していない\",,{_cap_blank}''' "
          "AppendNewLine: True IfFileExists: File.IfFileExists.Append Encoding: File.FileEncoding.UTF8")
        A(f"{inner}    NEXT LOOP")
        A(f"{inner}END")
    else:
        A(f"{inner}# skip 列に値がある行は飛ばす")
        A(f"{inner}IF Row['skip'] <> $'''''' THEN")
        A(f"{inner}    SET SkipCount TO SkipCount + 1")
        A(f"{inner}    File.WriteText File: ResultFile "
          f"TextToWrite: $'''%RowId%,%RowKey%,スキップ,,,{_cap_blank}''' AppendNewLine: True "
          "IfFileExists: File.IfFileExists.Append Encoding: File.FileEncoding.UTF8")
        A(f"{inner}    NEXT LOOP")
        A(f"{inner}END")
    A("")
    A(f"{inner}# 件数上限。打ち切った行も記録に残す（どこから再開するか分かる）")
    A(f"{inner}IF Attempted >= MaxItems THEN")
    A(f"{inner}    File.WriteText File: ResultFile "
      f"TextToWrite: $'''%RowId%,%RowKey%,未実行,\"件数上限 %MaxItems% 件に達したため\",,{_cap_blank}''' "
      "AppendNewLine: True IfFileExists: File.IfFileExists.Append Encoding: File.FileEncoding.UTF8")
    A(f"{inner}    NEXT LOOP")
    A(f"{inner}END")
    A(f"{inner}SET Attempted TO Attempted + 1")
    A("")
    A(f"{inner}# 直前の件が失敗していたら、起点に復帰してから始める。")
    A(f"{inner}# 失敗した画面のまま次の件を始めると 1 件の失敗が全件に連鎖する。")
    A(f"{inner}IF PrevFailed THEN")
    if recover:
        for st in recover:
            _GEN["frame"] = _frame_of(st)
            t = st.get("type")
            if t == "comment":
                A(f"{inner}    # 💬 {_safe_comment(st.get('text', ''), cols)}")
            elif t in ("click", "doubleClick", "change"):
                cands = _candidates(st)
                act = "fill" if t == "change" else "click"
                L.extend(_robin_act_best_effort(
                    cands, act, st.get("value", ""), inner + "    ",
                    f"復帰: {act} {cands[0] if cands else ''}", cols))
            elif t == "navigate":
                A(f"{inner}    SET UrlBody TO $'''{{\"url\": \"%TargetUrl%\"}}'''")
                A(_web("GoUrl", "Post", "UrlBody", "UrlResp", "UrlStatus", inner + "    "))
                A(f"{inner}    WAIT 2")
        _GEN["frame"] = None
    elif start_url:
        A(f"{inner}    # batch に recover が無いので、開始 URL を開き直して復帰する。")
        A(f"{inner}    # ログインが必要なサイトではセッションが切れる可能性があるため、")
        A(f"{inner}    # 録画に recover セクションを用意するほうが確実。")
        A(f"{inner}    SET UrlBody TO $'''{{\"url\": \"%TargetUrl%\"}}'''")
        A(_web("GoUrl", "Post", "UrlBody", "UrlResp", "UrlStatus", inner + "    "))
        A(f"{inner}    WAIT 2")
    else:
        A(f"{inner}    # ★ 復帰手順が定義されていない。batch に recover を追加すること。")
        A(f"{inner}    #   このままでは 1 件失敗すると以降が連鎖して失敗する。")
    A(f"{inner}    # 復帰の直後は画面がまだ切り替わりきっていないことがある。")
    A(f"{inner}    # 実 EDI では、戻った直後にメニューを押そうとして空振りした。")
    A(f"{inner}    WAIT 2")
    A(f"{inner}    SET PrevFailed TO False")
    A(f"{inner}END")
    A(f"{inner}# 悲観的に置く。最後まで通れば False に戻る（フラグを立てる箇所が 1 行で済む）")
    A(f"{inner}SET PrevFailed TO True")
    A("")
    A(f"{inner}# 日時つきのファイル名を作る。MM は月、mm は分。")
    A(f"{inner}DateTime.GetCurrentDateTime.Local "
      "DateTimeFormat: DateTime.DateTimeFormat.DateAndTime CurrentDateTime=> NowDt")
    A(f"{inner}Text.ConvertDateTimeToText.FromCustomDateTime DateTime: NowDt "
      "CustomFormat: $'''yyyyMMdd_HHmmss''' Result=> Stamp")
    A(f"{inner}Text.ConvertDateTimeToText.FromCustomDateTime DateTime: NowDt "
      "CustomFormat: $'''yyyy/MM/dd HH:mm:ss''' Result=> RecStamp")
    A(f"{inner}# エビデンスのファイル名。書式は冒頭の ShotNameFmt で決める。")
    A(f"{inner}SET ShotName TO ShotNameFmt")
    for _ln in _name_expand(shot_name, "ShotName", inner):
        A(_ln)
    for _ln in _shot_cols_expand(shot_name, "ShotName", inner, cols):
        A(_ln)
    A(f"{inner}SET ShotPath TO $'''%ShotDir%\\\\%ShotName%.png'''")
    A(f"{inner}SET FailShot TO $'''%ShotDir%\\\\fail_%ShotName%.png'''")
    if has_shot:
        A(f"{inner}SET ShotWarn TO {_robin_str('')}")
    if dl_only:
        A(f"{inner}# 画面を撮らないフローなので、エビデンスの列には落ちてきたファイルの場所を入れる")
        A(f"{inner}SET EvPath TO {_robin_str('')}")
    if share:
        L.extend(_robin_share_dir(share["folder"], cols, inner))
    A(f"{inner}File.WriteText File: LogFile "
      "TextToWrite: $'''[%RecStamp%] %RowId% / %RowKey% 開始''' AppendNewLine: True "
      "IfFileExists: File.IfFileExists.Append Encoding: File.FileEncoding.UTF8")
    A(f"{inner}File.WriteText File: RunMark TextToWrite: $'''実行中,%RowId%''' AppendNewLine: True "
      "IfFileExists: File.IfFileExists.Overwrite Encoding: File.FileEncoding.UTF8")
    if uses_xframe:
        # 前の件が埋め込み画面の中で失敗して次へ進んだときのために、いちばん外の画面から始める
        L.extend(_robin_frame_top(inner))
        for _h in xhosts:
            L.extend(_robin_leave_host_page(_h, inner))
        if xhosts:
            A(f"{inner}SET CdpTgtBefore TO $'''null'''")
    A("")

    m = 0
    xf_cur = None
    for si, st in enumerate(loop_steps):
        t = st.get("type")
        if t != "comment":
            xf = _xframe_of(st)
            xk = (tuple(xf), _frame_host(st)) if xf is not None else None
            if xk != xf_cur:
                if xf_cur is not None:
                    L.extend(_robin_frame_top(inner, xf_cur[1]))
                if xf is not None:
                    L.extend(_robin_frame_in(xf, inner, _frame_host(st)))
                    if _frame_host(st):
                        L.extend(_robin_fail(inner, _cap_vals))
                xf_cur = xk
        # 埋め込み画面の中へ切り替えたあとは、その画面がいちばん外になる
        _GEN["frame"] = None if xf_cur is not None else _frame_of(st)
        if t != "comment" and xf_cur is None and _next_opens_host(loop_steps, si):
            L.extend(_robin_snapshot_frames(inner))
        if t == "comment":
            A(f"{inner}# 💬 {_safe_comment(st.get('text', ''), cols)}")
            continue
        if t == "screenshot":
            L.extend(_robin_wait_idle(inner))
            A(f"{inner}# エビデンス保存（名前は冒頭の ShotNameFmt で決まる）")
            A(f"{inner}# WebDriver に撮らせるとページの表示領域だけが写る。")
            A(f"{inner}# デスクトップや他ウィンドウは写らず、フォーカスにも依存しない。")
            A(f"{inner}# 逆にスクロールしないと見えない範囲は写らない点に注意。")
            L.extend(_robin_shot_checked(inner))
            if share and share["shots"]:
                L.extend(_robin_share_copy("ShotPath", "ShotPath", inner))
            A("")
            continue
        if t == "scrollFind":
            m += 1
            text = st.get("text", "")
            A(f"{inner}# 一覧に検索欄が無い画面で、目的の行を探す。")
            L.extend(_robin_scroll_until(text, inner, m, cols,
                                         int(st.get("tries", 20) or 20)))
            L.extend(_robin_fail(inner, _cap_vals))
            A("")
            continue
        if t == "capture":
            m += 1
            nm = str(st.get("name", "")).strip() or "取得値"
            cands = _robin_filter_candidates(_candidates(st))
            A(f"{inner}# 画面に出た値を読み取って、結果 CSV の「{nm}」列に残す。")
            A(f"{inner}# 次のバッチはこの CSV をそのまま明細として読める。")
            L.extend(_robin_wait_idle(inner))
            L.extend(_robin_capture(cands, f"Cap{caps.index(nm) + 1}", inner, m,
                                    f"capture {nm}", cols,
                                    str(st.get("extract", "")),
                                    str(st.get("key", "") or "")))
            L.extend(_robin_fail(inner, _cap_vals))
            A("")
            continue
        if t == "download":
            m += 1
            cands = _robin_filter_candidates(_candidates(st))
            A(f"{inner}# ダウンロードしたファイルをエビデンスにする。")
            A(f"{inner}# 画面に内容が出ず、Excel や PDF を受け取って初めて分かる業務向け。")
            L.extend(_robin_download(cands, st.get("name", "") or shot_name,
                                     inner, m, cols, save_link=bool(st.get("saveLink")),
                                     check=check_of(st),
                                     share=bool(share and share["downloads"]),
                                     ev=dl_only))
            L.extend(_robin_fail(inner, _cap_vals))
            A("")
            continue
        if t == "assertText":
            m += 1
            text = st.get("text", "")
            A(f"{inner}# 完了確認。「ボタンは押せたが実際には処理されていない」を検知する。")
            _tmo = int(st.get("timeout", 0) or 0)
            if _tmo > 0:
                # 押してから出るまで時間がかかる画面。出るまで見直す。
                L.extend(_robin_assert_wait(text, inner, m, cols, _tmo))
            else:
                L.extend(_robin_act([], "exists", text, inner,
                                    f"完了確認: {text}", m, cols))
            L.extend(_robin_fail(inner, _cap_vals))
            A("")
            continue
        if t == "change" and st.get("typeKeys"):
            m += 1
            L.extend(_robin_type_keys(st, inner, m, cols))
            L.extend(_robin_fail(inner, _cap_vals))
            A(f"{inner}WAIT 1")
            A("")
            continue
        if t in ("click", "doubleClick", "change"):
            m += 1
            cands = _candidates(st)
            action = "fill" if t == "change" else "click"
            L.extend(_robin_act(cands, action, st.get("value", ""), inner,
                                f"{action} {cands[0] if cands else ''}", m, cols))
            L.extend(_robin_fail(inner, _cap_vals))
            A(f"{inner}WAIT 1")
            A("")
            continue
        if t == "press":
            m += 1
            L.extend(_robin_press(st, inner, m, cols))
            L.extend(_robin_fail(inner, _cap_vals))
            A(f"{inner}WAIT 1")
            A("")
            continue
    if xf_cur is not None:
        L.extend(_robin_frame_top(inner, xf_cur[1]))
        A("")
    _GEN["frame"] = None

    _ev = "%EvPath%" if dl_only else "%ShotPath%"
    if wb:
        L.extend(_robin_wb_write(wb, xlsx, id_col, caps, inner))
    A(f"{inner}# ここまで来たら成功")
    A(f"{inner}SET PrevFailed TO False")
    A(f"{inner}SET OkCount TO OkCount + 1")
    A(f"{inner}File.WriteText File: ResultFile "
      f"TextToWrite: $'''%RowId%,%RowKey%,成功,{_ok_reason},\"{_ev}\",%RecStamp%{_cap_vals}''' "
      "AppendNewLine: True IfFileExists: File.IfFileExists.Append Encoding: File.FileEncoding.UTF8")
    A(f"{inner}File.WriteText File: LogFile "
      "TextToWrite: $'''[%RecStamp%] %RowId% / %RowKey% 成功''' AppendNewLine: True "
      "IfFileExists: File.IfFileExists.Append Encoding: File.FileEncoding.UTF8")
    A(f"{ind}END")
    A("END")
    A("")
    if wb and xlsx:
        A("# 書き込み用に開いていた明細を閉じる（1 件ごとに保存してあるので、保存せずに閉じる）")
        A("IF WbOpen THEN")
        A("    Excel.CloseExcel.Close Instance: WbExcel")
        A("    SET WbOpen TO False")
        A("END")
        A("")

    # ---- teardown / 後片付け ----
    if teardown:
        A("# ================= 後処理（batch の teardown）=================")
        for st in teardown:
            _GEN["frame"] = _frame_of(st)
            t = st.get("type")
            if t == "comment":
                A(f"# 💬 {_safe_comment(st.get('text', ''), cols)}")
            elif t in ("click", "doubleClick", "change"):
                cands = _candidates(st)
                act = "fill" if t == "change" else "click"
                L.extend(_robin_act_best_effort(
                    cands, act, st.get("value", ""), "",
                    f"後処理: {act} {cands[0] if cands else ''}", cols))
        _GEN["frame"] = None
        A("")

    # 結果を見る用の Excel は、明細が Excel で、フローの設定で選んだときだけ作る（既定は作らない）。
    # 再実行も次のフローも結果 CSV だけを読むので、無くても仕組みは困らない。作らなければ終わりも速い
    if result_xlsx is None:
        result_xlsx = bool(((batch or {}).get("options") or {}).get("resultXlsx"))
    make_xls = bool(xlsx and result_xlsx)
    # 共有フォルダに置き直すと結果 CSV の行が直るので、見る用の Excel はそのあとに作る
    if make_xls and not share:
        L.extend(_robin_result_xlsx(6 + len(caps) + len(carry)))
    A("# ================= 後片付け =================")
    A("# セッションを張れなかったときは QuitUrl が無いので投げない。")
    A("IF SessionOk THEN")
    A(_web("QuitUrl", "Delete", None, "QuitResp", "QuitStatus"))
    A("END")
    A("System.TerminateProcess.TerminateProcessByName ProcessName: DriverProc")
    if share:
        A("")
        A("# ================= 共有フォルダに置けなかったものを、もう一度置く =================")
        A("# 流しているあいだに Box Drive が追いつくことが多いので、ブラウザーを閉じたあとにまとめて試し直す")
        A("SET PendLeft TO 0")
        A("IF Halt = False THEN")
        L.extend(_robin_share_redo("    "))
        A("END")
        if make_xls:
            L.extend(_robin_result_xlsx(6 + len(caps) + len(carry)))
        A("")
    A("# 最後まで来た印（PAD ごと止まらなかった）")
    A("File.WriteText File: RunMark TextToWrite: $'''完了''' AppendNewLine: True "
      "IfFileExists: File.IfFileExists.Overwrite Encoding: File.FileEncoding.UTF8")
    A("# 件数。再実行のときは、前回の成功のまま残した件数も出す")
    A(f"SET DoneMsg TO {_robin_str('成功 %OkCount% / 失敗 %NgCount% / スキップ %SkipCount%')}")
    A("IF RetryMode THEN")
    A(f"    SET DoneMsg TO {_robin_str('%DoneMsg% / 前回の成功のまま %KeptCount%')}")
    A("END")
    if share:
        A("IF PendLeft > 0 THEN")
        A(f"    SET DoneMsg TO {_robin_str('%DoneMsg% / 共有フォルダにまだ置けていない %PendLeft% 件（%SharePending%）')}")
        A("END")
    A("IF Halt = False THEN")
    A("    Display.ShowMessageDialog.ShowMessage Title: $'''完了''' "
      "Message: $'''%DoneMsg%"
      "（上限 %MaxItems% 件）  結果CSV: %ResultFile%" +
      ("%XlsNote%" if make_xls else "") + "''' "
      "Icon: Display.Icon.Information Buttons: Display.Buttons.OK "
      "DefaultButton: Display.DefaultButton.Button1 IsTopMost: True ButtonPressed=> Btn")
    A("END")
    A("IF Halt THEN")
    A("    DateTime.GetCurrentDateTime.Local "
      "DateTimeFormat: DateTime.DateTimeFormat.DateAndTime CurrentDateTime=> HaltDt")
    A(f"    Text.ConvertDateTimeToText.FromCustomDateTime DateTime: HaltDt "
      f"CustomFormat: {_robin_str('yyyy/MM/dd HH:mm:ss')} Result=> HaltStamp")
    A(f"    File.WriteText File: LogFile "
      f"TextToWrite: {_robin_str('[%HaltStamp%] 中止 %HaltReason%')} "
      f"AppendNewLine: True IfFileExists: File.IfFileExists.Append Encoding: File.FileEncoding.UTF8")
    A("    Display.ShowMessageDialog.ShowMessage Title: $'''中止''' "
      "Message: $'''明細を1件も処理せずに中止しました。理由：%HaltReason%。"
      "詳細は pad_progress.log を確認してください。''' "
      "Icon: Display.Icon.Warning Buttons: Display.Buttons.OK "
      "DefaultButton: Display.DefaultButton.Button1 IsTopMost: True ButtonPressed=> Btn")
    A("END")

    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    # 収集した参照列を、ループ先頭の変数取り出しに展開する（Col1 = ID 列）
    sets = [f"        SET Col{i + 1} TO Row['{c}']" for i, c in enumerate(cols)]
    if xlsx:
        sets = (sets[:1] + _robin_xlsx_skip_empty("        ") + sets[1:]
                + _robin_xlsx_untime(len(cols), "        "))
    colvars = "\n".join(sets)
    body = "\n".join(L).replace("@@COLVARS@@", colvars) + "\n" + "\n".join(embed)
    warns = _lint_robin(body.split("\n"))
    if warns:
        print(f"  ⚠ 上記 {len(warns)} 件は貼り付けが無視される可能性があります")
    with open(path, "w", encoding="utf-8") as f:
        f.write(body + "\n")
    # 共通 JavaScript は別ファイルにも出す（長い 1 行が貼れないときの逃げ道）
    js_path = os.path.splitext(path)[0]
    if js_path.endswith(".robin"):
        js_path = js_path[: -len(".robin")]
    js_path += ".jsact.js"
    with open(js_path, "w", encoding="utf-8") as f:
        f.write(js_one + "\n")
    return os.path.abspath(path)


# ドライバーをベンダーから直接取るときに使うコマンド。引用符を書かずに済むよう、
# レジストリのキーは空白の無いものを直接指定し、区切り文字は [char]46 で表す。
# [Console]::Write は改行を付けないので、結果をそのまま URL に埋め込める。
_EDGE_VER_CMD = ("powershell -NoProfile -Command [Console]::Write("
                 "(Get-ItemProperty HKCU:\\Software\\Microsoft\\Edge\\BLBeacon).version)")
_CHROME_VER_CMD = ("powershell -NoProfile -Command [Console]::Write("
                   "(Get-ItemProperty HKCU:\\Software\\Google\\Chrome\\BLBeacon)"
                   ".version.Split([char]46)[0])")


# Windows のプロキシ設定を 1 回で読む。引用符を使わずに書くため、
# 「Internet Settings」の空白は * で、記号は [char] で表している。
#   -          … 設定がオフ（直結）
#   ?          … 読めない、または http=…;https=… の書き方（自動にしない）
#   host:port  … 使うプロキシ
_PROXY_AUTO_CMD = (
    "powershell -NoProfile -Command $p=Get-ItemProperty "
    "HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Internet*Settings; "
    "$s=[string]$p.ProxyServer; "
    "if ($p.ProxyEnable -ne 1) {[Console]::Write([char]45)} "
    "elseif ($s -match [char]61 -or $s -match [char]59 -or $s.Trim().Length -eq 0) "
    "{[Console]::Write([char]63)} "
    "else {[Console]::Write($s.Trim())}")


def _emit_proxy_auto(A) -> None:
    """ProxyAuto のとき、Windows のプロキシ設定に合わせて UseProxy / ProxyAddr を決める。

    社内ではプロキシがオン、社外ではオフに切り替わる PC がある。手で決めた値の
    ままだと、社外で社内プロキシへ取りに行って時間切れ（curl 28）になる。
    ドライバーの取得より前に決める必要がある。"""
    A("")
    A("# --- プロキシの自動判定（ProxyAuto = True のとき）---")
    A("# ドライバーの取得もブラウザーの通信も、ここで決めた UseProxy / ProxyAddr を使う。")
    A("# PxOut: - は設定オフ、? は自動にしない、それ以外は使うプロキシの host:port")
    A("IF ProxyAuto THEN")
    # 1 行が長くなりすぎないよう、3 つに分けて継ぎ足す（中に % は無い）
    # 区切りの空白は次の行の先頭に置く（行末の空白は見落としやすい）
    _a1 = _PROXY_AUTO_CMD.index("; ") + 1
    _a2 = _PROXY_AUTO_CMD.index("} elseif")
    _px = [_PROXY_AUTO_CMD[:_a1], _PROXY_AUTO_CMD[_a1:_a2], _PROXY_AUTO_CMD[_a2:]]
    A(f"    SET PxCmd TO {_robin_str(_px[0])}")
    A("    SET PxCmd TO " + _robin_str("%PxCmd%" + _px[1]))
    A("    SET PxCmd TO " + _robin_str("%PxCmd%" + _px[2]))
    A(_dos("PxCmd", "PxOut", "PxErr", "PxExit", 60, "    "))
    A("    SET PxNote TO " + _robin_str(
        "自動判定できないため手の設定を使用 UseProxy=%UseProxy% ProxyAddr=%ProxyAddr%"))
    A(f"    IF PxOut = {_robin_str('-')} THEN")
    A("        SET UseProxy TO False")
    A("        SET PxNote TO " + _robin_str("自動: Windows のプロキシ設定がオフ → 直結"))
    A("    END")
    A(f"    IF PxOut <> {_robin_str('-')} THEN")
    A(f"        IF PxOut <> {_robin_str('?')} THEN")
    A(f"            IF PxOut <> {_robin_str('')} THEN")
    A("                SET UseProxy TO True")
    A("                SET ProxyAddr TO PxOut")
    A("                SET PxNote TO " + _robin_str(
        "自動: Windows のプロキシ設定がオン → %ProxyAddr%"))
    A("            END")
    A("        END")
    A("    END")
    A("ELSE")
    A("    SET PxNote TO " + _robin_str("手の設定 UseProxy=%UseProxy% ProxyAddr=%ProxyAddr%"))
    A("END")
    A("File.WriteText File: LogFile TextToWrite: " + _robin_str("[プロキシ] %PxNote%")
      + " AppendNewLine: True IfFileExists: File.IfFileExists.Append"
      " Encoding: File.FileEncoding.UTF8")
    A("")


def _dos(cmd_var: str, out_var: str, err_var: str, exit_var: str,
         timeout: int, indent: str = "") -> str:
    """DOS コマンドの実行（実機で確認済みの書式）。"""
    return (f"{indent}Scripting.RunDOSCommand.RunDOSCommandAndFailOnTimeout "
            f"DOSCommandOrApplication: {cmd_var} WorkingDirectory: BaseDir "
            f"Timeout: {timeout} StandardOutput=> {out_var} "
            f"StandardError=> {err_var} ExitCode=> {exit_var}")


def _folder_get_sorted(folder_var: str, filter_var: str, out_var: str) -> str:
    """更新日時の新しい順にファイルを取る。落ちてきたばかりのものが先頭に来る。"""
    return (f"Folder.GetFiles Folder: {folder_var} FileFilter: {filter_var} "
            "IncludeSubfolders: False FailOnAccessDenied: True "
            "SortBy1: Folder.SortBy.LastModified SortDescending1: True "
            "SortBy2: Folder.SortBy.Name SortDescending2: False "
            "SortBy3: Folder.SortBy.LastAccessed SortDescending3: False "
            f"Files=> {out_var}")


def _folder_get(folder_var: str, filter_var: str, out_var: str) -> str:
    """フォルダー内のファイル取得。並べ替えの列挙は Folder.SortBy.○○（実機確認済み）。"""
    return (f"Folder.GetFiles Folder: {folder_var} FileFilter: {filter_var} "
            "IncludeSubfolders: False FailOnAccessDenied: True "
            "SortBy1: Folder.SortBy.Name SortDescending1: False "
            "SortBy2: Folder.SortBy.LastModified SortDescending2: False "
            "SortBy3: Folder.SortBy.LastAccessed SortDescending3: False "
            f"Files=> {out_var}")


def _origin_hint(batch: dict, cands: list) -> str:
    """起点画面の案内文を、人が読める形で作る。

    「#POS_SHIPMENTS が見える画面まで進めて」では、その ID が画面のどこを
    指すのか利用者には分からない。次の順で探す。

      1. バッチ定義の originHint（例: "納入"）。人が書いたものが一番確実
      2. 候補の aria/ や text/ の名前。画面に出ている文字なので目で探せる
      3. どちらも無ければ、ID は出さずに文言だけで案内する
    """
    named = str(batch.get("originHint", "")).strip()
    if named:
        return "「" + named + "」が見える画面"
    for c in cands:
        for pre in ("aria/", "text/"):
            if c.startswith(pre):
                name = c[len(pre):].split("[")[0].strip()
                if name:
                    return "「" + name + "」が見える画面"
    return "繰り返しの最初の操作ができる画面"


def _warn_exec_paths(args) -> None:
    """実行環境のパスを渡すべき引数に、変換環境のパスが来ていないか警告する。

    --details / --driver-exe / --pad-out-dir は生成物に文字列として埋め込まれ、
    PAD を動かす PC 側で解決される。ここにリポジトリ相対のパスを渡すと生成は
    成功してしまい、実行時に「CSVファイルから読み取る」などが失敗する。
    生成時点で気づけるように、Windows の絶対パスに見えないものを指摘する。"""
    def looks_windows_abs(s: str) -> bool:
        return len(s) > 2 and s[1] == ":" and s[2] in "\\/" or s.startswith("\\\\")

    checks = [("--details", args.details),
              ("--driver-dir", args.driver_dir) if getattr(args, "driver_dir", "")
              else ("--driver-exe", args.driver_exe),
              ("--pad-out-dir", args.pad_out_dir)]
    # --driver-exe は互換用で、フォルダだけを使う。独自のファイル名は効かない。
    if not getattr(args, "driver_dir", "") and args.driver_exe:
        name = args.driver_exe.replace("/", "\\").rsplit("\\", 1)[-1].lower()
        if name not in ("msedgedriver.exe", "chromedriver.exe"):
            print(f"  ⚠ --driver-exe のファイル名（{name}）は使われません。"
                  "フォルダだけを取り、ファイル名はブラウザーに合わせて"
                  " msedgedriver.exe / chromedriver.exe になります。")
    bad = [(name, val) for name, val in checks if val and not looks_windows_abs(val)]
    if not bad:
        return
    print("  ⚠ 実行環境（PAD を動かす PC）のパスに見えない引数があります。")
    print("    生成物にそのまま埋め込まれるため、実行時に読み取りが失敗します。")
    for name, val in bad:
        print(f"      {name} = {val}")
    print('    例: --details "C:\\temp\\sample_batch.csv"')


def _use_utf8_stdout() -> None:
    """標準出力を UTF-8 にする。

    完了メッセージに 📄 や ⚠ を使っているため、コンソールのコードページが
    cp1252（英語版 Windows など）だと UnicodeEncodeError で落ちる。日本語版の
    Windows では起きないので気づきにくいが、EXE を配ったときに相手側の
    ロケール次第で壊れる。errors="replace" も付けて、万一表示できない文字が
    あっても処理そのものは止めない。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


# セクションごとに生成器が扱えるステップ種別。ここに無い種別を書いても
# 黙って捨てられるため、生成時に警告する。たとえば setup に assertText を
# 置いても何も出力されない（起点の確認はループ先頭の要素から自動生成する）。
SECTION_STEPS = {
    "setup": {"comment", "setViewport", "navigate", "click", "doubleClick", "change"},
    "loop": {"comment", "screenshot", "assertText", "click", "doubleClick", "change", "press",
             "download", "capture", "scrollFind"},
    "recover": {"comment", "navigate", "click", "doubleClick", "change"},
    "teardown": {"comment", "click", "doubleClick", "change"},
}


def _warn_unsupported_steps(batch: dict) -> list:
    """バッチ定義の中で、そのセクションでは無視される種別を拾う。"""
    warns = []
    # 手動ログイン専用なので、ログイン操作は変換に含めない。録画に混ざって
    # いたら知らせる。生成物には入らないが、録画ファイル自体に平文が残る。
    if any(st.get("type") == "change" for st in batch.get("setup") or []):
        warns.append(
            "setup の入力操作は変換に含めません（PAD 版は手動ログイン専用）。"
            "起点までの移動はクリックだけを再生します。"
            "録画はログイン直後から始めてください。"
            "録画 JSON にパスワードが残っている場合は削除を")
    for sec, allowed in SECTION_STEPS.items():
        for i, st in enumerate(batch.get(sec) or [], 1):
            t = st.get("type", "")
            if t and t not in allowed:
                warns.append(
                    f"{sec} の {i} 番目: 種別 '{t}' は {sec} では無視されます"
                    f"（使えるのは {' / '.join(sorted(allowed))}）")
    return warns


def main() -> None:
    _use_utf8_stdout()
    p = argparse.ArgumentParser(
        description="PAD 版バッチの参照実装（WebDriver を HTTP 直叩き・拡張機能不要）")
    p.add_argument("--batch", help="バッチ定義 JSON")
    p.add_argument("--details", help="明細 CSV / xlsx")
    p.add_argument("--from-robin", default="",
                   help="この変換器で作った Robin から、埋め込まれたバッチ定義を取り出す"
                        "（埋め込みが無い古い Robin は読み解いて組み立てる）")
    p.add_argument("--target-url", default="",
                   help="開くページ（TargetUrl）。録画の URL の代わりに使う（--from-robin では取り出す"
                        "バッチ定義に残す）。ログイン後の URL ではなく、ログイン前の入り口の URL を書く")
    p.add_argument("--use-embedded", action="store_true",
                   help="--from-robin で、PAD で手直しされていても埋め込み（手直しの前）をそのまま使う")
    p.add_argument("--save-batch", default="",
                   help="--from-robin で取り出したバッチ定義の保存先（既定: Robin と同じ名前の .batch.json）")
    p.add_argument("--values", help="共通値 JSON（任意）")
    p.add_argument("--id-column", help="ID 列（既定: 先頭列）")
    p.add_argument("--driver-url", default="http://127.0.0.1:9515",
                   help="WebDriver の URL（既定: http://127.0.0.1:9515）")
    p.add_argument("--browser-name", default="MicrosoftEdge",
                   help="MicrosoftEdge / chrome")
    p.add_argument("--out-dir", default="output")
    p.add_argument("--trace", help="PAD 用手順書（Markdown）の出力先")
    p.add_argument("--robin", help="PAD に貼り付ける Robin コードの出力先（ブラウザ操作は不要）")
    p.add_argument("--driver-dir", default="",
                   help="ドライバーの置き場所（フォルダ）。ファイル名はブラウザーに合わせて "
                        "msedgedriver.exe / chromedriver.exe になる。自動取得オフのときだけ使う")
    p.add_argument("--driver-exe", default=r"C:\WebDriver\msedgedriver.exe",
                   help="（互換用）ドライバーのパス。フォルダだけが使われる。"
                        "--driver-dir があればそちらを優先")
    p.add_argument("--pad-out-dir", default=r"C:\PAD\output",
                   help="Robin 生成時に埋め込む出力フォルダ")
    p.add_argument("--pad-browser", choices=["edge", "chrome"], default=None,
                   help="生成する Robin が使うブラウザー（既定 edge）。"
                        "生成後も Robin 冒頭の Browser を書き換えれば切り替えられる")
    p.add_argument("--shot-name", default="@ID@__@KEY@__@STAMP@",
                   help="エビデンスのファイル名（拡張子なし）。"
                        "@ID@ / @KEY@ / @STAMP@ と {{列名}} を差し込める。"
                        "例: 【注文受諾】{{プロジェクト番号}}_〇〇株式会社")
    p.add_argument("--details-from-result", action="store_true",
                   help="明細として、前のフローの結果 CSV（バッチ定義の options.sourceResult。空なら pad_result.csv）を読む。"
                        "登録側が capture で記録した番号をそのまま使うとき。"
                        "こちらの結果は options.resultName（空なら pad_result_2.csv）に出る")
    p.add_argument("--download-dir", default="",
                   help="ダウンロードの受け取り先（既定: BaseDir の下の download）。"
                        "実行環境のパスを渡すこと。"
                        "ログや結果CSVと同じフォルダにすると、待機中に更新された"
                        "ログを拾って付け替えてしまうので、専用のフォルダにする")
    p.add_argument("--auto-driver", action=argparse.BooleanOptionalAction, default=True,
                   help="ドライバーを自動取得する（既定オン。外すときは --no-auto-driver）")
    p.add_argument("--share-root", default="",
                   help="共有フォルダ（Box Drive・OneDrive など）の置き場所。先頭の ~ は"
                        "ユーザーのフォルダ。バッチ定義の options.shareFolder があるときに使う")
    p.add_argument("--result-xlsx", action=argparse.BooleanOptionalAction, default=None,
                   help="明細が .xlsx のとき、結果を見る用の pad_result_日時.xlsx も作る"
                        "（既定はバッチ定義の options.resultXlsx、無ければ作らない）")
    p.add_argument("--show-driver-info", action=argparse.BooleanOptionalAction, default=True,
                   help="起動時にドライバー確認のダイアログを出す（既定オン。外すときは "
                        "--no-show-driver-info。バージョンが合わないときと失敗したときは必ず出る）")
    p.add_argument("--proxy-auto", action=argparse.BooleanOptionalAction, default=True,
                   help="Windows のプロキシ設定に合わせて直結／プロキシを切り替える"
                        "（既定オン。外すときは --no-proxy-auto）")
    p.add_argument("--step-wait", type=int, default=None,
                   help="要素が見つかるまで待つ上限（秒）。既定はバッチ定義の options.stepWait、"
                        "無ければ 15")
    p.add_argument("--prefer-clickable", action=argparse.BooleanOptionalAction, default=None,
                   help="目印に合う要素が複数あるとき、押して動く要素を優先する"
                        "（既定はバッチ定義の options、無ければオン）")
    p.add_argument("--blur-after-fill", action=argparse.BooleanOptionalAction, default=None,
                   help="入力のあとフォーカスを外す（既定はバッチ定義の options、無ければオン）")
    p.add_argument("--wait-idle", action=argparse.BooleanOptionalAction, default=None,
                   help="各操作の前に、画面が落ち着く（自動送信の予約・通信・読み込みが終わる）まで待つ"
                        "（既定はバッチ定義の options、無ければオフ）")
    p.add_argument("--win-w", type=int, default=0,
                   help="ブラウザーの幅（既定: 録画の setViewport、無ければ 1250）")
    p.add_argument("--win-h", type=int, default=0,
                   help="ブラウザーの高さ（既定: 録画の setViewport、無ければ 900）")
    p.add_argument("--proxy", default="",
                   help="外部サイト用プロキシ host:port（例 proxy.example.com:8080）。"
                        "localhost/file:// は通さない。省略時はプロキシなし。"
                        "--proxy-auto のときは、自動で決められない場合にだけ使う")
    p.add_argument("--max-items", type=int, default=0,
                   help="処理する件数の上限。Robin では MaxItems になる（既定 1）")
    p.add_argument("--stop-on-error", action="store_true")
    args = p.parse_args()

    if args.from_robin:
        with open(args.from_robin, encoding="utf-8-sig") as f:
            got, how, notes = robin_to_batch(f.read(), use_embedded=args.use_embedded)
        if got is None:
            p.error(f"{args.from_robin}: " + " / ".join(notes))
        got = set_target_url(got, args.target_url)
        _warn_session_url(get_target_url(got))
        out = args.save_batch or re.sub(r"(\.robin)?\.txt$", "", args.from_robin) + ".batch.json"
        with open(out, "w", encoding="utf-8") as f:
            json.dump(got, f, ensure_ascii=False, indent=2)
            f.write("\n")
        if how in ("embed", "edited"):
            print(f"📄 バッチ定義を取り出しました: {os.path.abspath(out)}")
            # 手直しがあれば、どこが違うかを並べる（埋め込みと中身の比べ合わせ）
            for n in notes:
                print(f"  ・{n}")
            if how == "edited":
                print("  （手直しの前の形が要るときは --use-embedded を付けて取り出し直す）")
        else:
            print(f"📄 バッチ定義が埋め込まれていないので、Robin を読み解いて組み立てました: "
                  f"{os.path.abspath(out)}")
            for n in notes:
                print(f"  ・{n}")
        return
    if not args.batch:
        p.error("--batch が必要です（Robin から取り出すときは --from-robin）")

    batch = set_target_url(load_recording(args.batch), args.target_url)
    # 明細・ダウンロード先・ID 列・ブラウザーは、指定が無ければバッチ定義の options から
    # （明細ファイル名・ダウンロードのフォルダ名は BaseDir からの名前）
    args.details, args.download_dir, _idc = flow_files(
        batch, args.pad_out_dir, args.details or "", args.download_dir or "", args.id_column or "")
    args.id_column = _idc or None
    _ob = (batch.get("options") or {}).get("browser")
    args.pad_browser = args.pad_browser or (_ob if _ob in ("edge", "chrome") else "edge")
    if not args.details:
        p.error("--details が必要です（バッチ定義に明細ファイル名 detailsName が無いため）")
    _warn_session_url(get_target_url(batch))
    common = load_recording(args.values) if args.values else {}
    # Robin 生成のみの場合、--details は「会社 PC 側のパス」でよく、手元に実体が無くてよい
    # Excel の明細を読むには openpyxl が要る。Robin を作るだけなら中身は列名の確認にしか
    # 使わないので、無ければ確認を飛ばす（Excel を読むのは PAD の側）。
    _no_xlsx_reader = False
    if details_is_xlsx(args.details) and os.path.exists(args.details):
        try:
            import openpyxl  # noqa: F401
        except ImportError:
            _no_xlsx_reader = True
    if args.robin and (not os.path.exists(args.details) or _no_xlsx_reader):
        if _no_xlsx_reader:
            print("  ⚠ openpyxl が無いので、明細（Excel）の列名は確かめずに Robin を作ります"
                  "（pip install openpyxl で確かめられます）")
        headers, rows = [args.id_column or "ID"], []
    else:
        headers, rows = load_details(args.details)
        if not rows and not args.robin:
            sys.exit("明細が 0 件です: " + args.details)
    id_col = args.id_column or headers[0]
    if id_col not in headers:
        sys.exit(f"ID 列 '{id_col}' が明細の列名にありません: {headers}")
    if args.max_items:
        rows = rows[:args.max_items]

    if args.robin:
        out = write_robin(batch, args.details, id_col, args.robin,
                          args.shot_name, args.download_dir,
                          args.details_from_result,
                          args.driver_exe, args.pad_out_dir, args.proxy,
                          args.auto_driver, args.pad_browser,
                          proxy_auto=args.proxy_auto,
                          max_items=args.max_items or 1,
                          win_w=args.win_w, win_h=args.win_h,
                          driver_dir=args.driver_dir,
                          step_wait=args.step_wait,
                          prefer_clickable=args.prefer_clickable,
                          blur_after_fill=args.blur_after_fill,
                          wait_idle=args.wait_idle,
                          show_driver_info=args.show_driver_info,
                          result_xlsx=args.result_xlsx,
                          share_root=args.share_root)
        js_out = out[:-len(".robin.txt")] + ".jsact.js" if out.endswith(".robin.txt") \
            else os.path.splitext(out)[0] + ".jsact.js"
        print(f"📄 PAD 用 Robin コード: {out}")
        print(f"📄 共通 JavaScript   : {js_out}")
        _warn_exec_paths(args)
        for w in _warn_unsupported_steps(batch):
            print("  ⚠ " + w)
        print(f"   → .js は PAD 実行 PC の {args.pad_out_dir} に置くこと")
        for ln in flow_summary(batch, args.details_from_result):
            print("   " + ln)
        if not args.trace:
            return

    os.makedirs(args.out_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    logf = open(os.path.join(args.out_dir, f"pad_{stamp}.log"), "w", encoding="utf-8")

    def log(msg: str = "") -> None:
        print(msg)
        logf.write(str(msg) + "\n")
        logf.flush()

    log(f"バッチ: {batch.get('title', '')}")
    log(f"明細: {args.details}（{len(rows)} 件 / ID列: {id_col}）")
    log(f"WebDriver: {args.driver_url}")

    trace: list = []
    drv = WebDriverHTTP(args.driver_url, args.browser_name, trace)
    results = None
    try:
        drv.start()
        results = run(batch, rows, common, drv, args.out_dir, id_col,
                      log=log, stop_on_error=args.stop_on_error)
    except Exception as e:
        log(f"\n❌ 続行できないエラーで中断しました: {str(e)[:300]}")
        log("   よくある原因: (1) msedgedriver.exe が未起動 "
            "(2) Edge とドライバのバージョン不一致 "
            "(3) {{SECRET:...}} の環境変数が未設定 (4) 開始 URL に到達できない")
    finally:
        drv.quit()

    if args.trace:
        log(f"\n📄 PAD 用手順書: {write_trace(trace, args.trace, batch.get('title', ''))}")

    if results is None:
        logf.close()
        sys.exit(2)

    import csv as _csv
    rp = os.path.join(args.out_dir, f"pad_result_{stamp}.csv")
    with open(rp, "w", newline="", encoding="utf-8-sig") as f:
        w = _csv.DictWriter(f, fieldnames=["ID", "結果", "理由", "エビデンス"])
        w.writeheader()
        w.writerows(results)
    ok = sum(1 for r in results if r["結果"] == "成功")
    ng = sum(1 for r in results if r["結果"] == "失敗")
    sk = sum(1 for r in results if r["結果"] == "スキップ")
    log(f"\n===== 結果: {len(results)} 件中  成功 {ok} / 失敗 {ng} / スキップ {sk} =====")
    log(f"結果 CSV: {rp}")
    logf.close()
    if ng:
        sys.exit(1)


if __name__ == "__main__":
    main()
