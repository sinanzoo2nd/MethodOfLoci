//@name method_of_loci_probe
//@display-name Method of Loci v1 실측 프로브
//@api 3.0
//@version 0.1.1
//@arg hub_url string {{name::Local Hub URL}}{{placeholder::http://127.0.0.1:8765}}
//@arg hub_token string {{name::Local Hub Bearer Token}}{{placeholder::loci_hub_...}}

(async () => {
  const api = globalThis.Risuai || globalThis.risuai;
  if (!api) return;

  const uiIds = [];
  let lastReportText = "";

  function sanitizeKeyList(obj) {
    if (!obj || typeof obj !== "object") return [];
    try {
      return Object.keys(obj).slice(0, 40);
    } catch {
      return [];
    }
  }

  async function timedFetch(url, options) {
    const t0 = Date.now();
    try {
      const resp = await api.nativeFetch(url, options);
      const elapsedMs = Date.now() - t0;
      const text = await resp.text();
      let jsonBody = null;
      try {
        jsonBody = JSON.parse(text);
      } catch {
        jsonBody = null;
      }
      return {
        ok: Boolean(resp.ok),
        status: resp.status,
        elapsedMs,
        body: jsonBody || text.slice(0, 300),
        error: "",
      };
    } catch (err) {
      return {
        ok: false,
        status: 0,
        elapsedMs: Date.now() - t0,
        body: null,
        error: String(err && err.message ? err.message : err),
      };
    }
  }

  async function runProbe(overrideUrl, overrideToken) {
    const savedUrl = String((await api.getArgument("hub_url")) || "http://127.0.0.1:8765").trim();
    const savedToken = String((await api.getArgument("hub_token")) || "").trim();
    const rawUrl = String(overrideUrl !== undefined ? overrideUrl : savedUrl || "http://127.0.0.1:8765")
      .trim()
      .replace(/\/+$/, "");
    const rawToken = String(overrideToken !== undefined ? overrideToken : savedToken).trim();

    if (overrideUrl !== undefined && typeof api.setArgument === "function") {
      try {
        await api.setArgument("hub_url", rawUrl);
      } catch {}
    }
    if (overrideToken !== undefined && typeof api.setArgument === "function") {
      try {
        await api.setArgument("hub_token", rawToken);
      } catch {}
    }

    const report = {
      timestamp: new Date().toISOString(),
      targetHubUrl: rawUrl,
      tokenProvided: Boolean(rawToken),
      runtime: null,
      tests: {},
      schemaShapeOnly: {},
    };

    try {
      if (typeof api.getRuntimeInfo === "function") {
        report.runtime = await api.getRuntimeInfo();
      }
    } catch (err) {
      report.runtime = { error: String(err) };
    }

    // 1. GET /api/v1/health (unauthenticated loopback + Origin/Host observation)
    report.tests.getHealthNoAuth = await timedFetch(`${rawUrl}/api/v1/health`, {
      method: "GET",
    });

    // 2. GET /api/v1/health with custom X-Loci-Hub-Token header (avoids Authorization warning)
    if (rawToken) {
      report.tests.getHealthCustomHeader = await timedFetch(`${rawUrl}/api/v1/health`, {
        method: "GET",
        headers: {
          "X-Loci-Hub-Token": rawToken,
        },
      });

      // 3. GET /api/v1/health with standard Authorization: Bearer header
      report.tests.getHealthBearerHeader = await timedFetch(`${rawUrl}/api/v1/health`, {
        method: "GET",
        headers: {
          Authorization: `Bearer ${rawToken}`,
        },
      });

      // 4. POST /api/v1/palace/wakeup with JSON body + X-Loci-Hub-Token
      report.tests.postWakeup = await timedFetch(`${rawUrl}/api/v1/palace/wakeup`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Loci-Hub-Token": rawToken,
        },
        body: JSON.stringify({ max_chars: 300 }),
      });
    } else {
      report.tests.authSkipped = "hub_token 인자가 비어 있어 인증 테스트를 건너뛰었습니다.";
    }

    // 5. Inspect ONLY structural key names of current character & chat (NEVER reads or sends text bodies)
    try {
      const charIdx = typeof api.getCurrentCharacterIndex === "function" ? await api.getCurrentCharacterIndex() : -1;
      const chatIdx = typeof api.getCurrentChatIndex === "function" ? await api.getCurrentChatIndex() : -1;
      const ch = typeof api.getCharacter === "function" ? await api.getCharacter() : null;
      const chat =
        charIdx >= 0 && chatIdx >= 0 && typeof api.getChatFromIndex === "function"
          ? await api.getChatFromIndex(charIdx, chatIdx)
          : null;
      const messages = chat && Array.isArray(chat.message) ? chat.message : [];
      const sampleMsg = messages.length > 0 ? messages[messages.length - 1] : null;
      report.schemaShapeOnly = {
        charIdx,
        chatIdx,
        charType: ch && ch.type ? String(ch.type) : "",
        charTopKeys: sanitizeKeyList(ch),
        charExtKeys: sanitizeKeyList(ch && ch.extensions),
        hasCcv3Data: Boolean(ch && ch.data && typeof ch.data === "object"),
        chatTopKeys: sanitizeKeyList(chat),
        chatIdField: chat && chat.id ? typeof chat.id : "absent",
        messageCount: messages.length,
        lastMessageKeys: sanitizeKeyList(sampleMsg),
        hasScriptState: Boolean(chat && chat.scriptstate && typeof chat.scriptstate === "object"),
      };
    } catch (err) {
      report.schemaShapeOnly = { error: String(err) };
    }

    lastReportText = JSON.stringify(report, null, 2);
    return lastReportText;
  }

  function renderPanel(initialUrl, initialToken, initialText) {
    document.body.innerHTML = "";
    document.body.style.cssText =
      "margin:0;padding:18px;background:#0e0f12;color:#e5e7eb;font-family:system-ui,-apple-system,sans-serif;";

    const wrap = document.createElement("div");
    wrap.style.cssText =
      "max-width:760px;margin:0 auto;display:flex;flex-direction:column;gap:12px;";

    const head = document.createElement("div");
    head.style.cssText = "display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;";

    const title = document.createElement("h2");
    title.textContent = "Method of Loci v1 · 포켓리스 실측 프로브";
    title.style.cssText = "margin:0;font-size:16px;color:#00d992;";

    const btnRow = document.createElement("div");
    btnRow.style.cssText = "display:flex;gap:8px;";

    const btnRun = document.createElement("button");
    btnRun.textContent = "저장 후 실측 실행";
    btnRun.style.cssText =
      "padding:6px 12px;border-radius:6px;border:1px solid #00d992;background:#00d992;color:#0b0d10;font-weight:700;cursor:pointer;";

    const btnCopy = document.createElement("button");
    btnCopy.textContent = "결과 JSON 복사";
    btnCopy.style.cssText =
      "padding:6px 12px;border-radius:6px;border:1px solid #334155;background:#1e293b;color:#f8fafc;cursor:pointer;";

    const btnClose = document.createElement("button");
    btnClose.textContent = "닫기";
    btnClose.style.cssText =
      "padding:6px 12px;border-radius:6px;border:1px solid #475569;background:transparent;color:#cbd5e1;cursor:pointer;";

    const formBox = document.createElement("div");
    formBox.style.cssText =
      "display:grid;grid-template-columns:1fr 1.4fr;gap:8px;padding:10px;border-radius:8px;border:1px solid #1f2937;background:#14171f;";

    const urlWrap = document.createElement("div");
    urlWrap.style.cssText = "display:flex;flex-direction:column;gap:4px;";
    const urlLbl = document.createElement("label");
    urlLbl.textContent = "Local Hub URL";
    urlLbl.style.cssText = "font-size:11px;color:#94a3b8;";
    const urlInp = document.createElement("input");
    urlInp.type = "text";
    urlInp.value = initialUrl || "http://127.0.0.1:8765";
    urlInp.placeholder = "http://127.0.0.1:8765";
    urlInp.style.cssText =
      "padding:7px 9px;border-radius:6px;border:1px solid #334155;background:#0b0d10;color:#f8fafc;font-family:monospace;font-size:12px;";
    urlWrap.append(urlLbl, urlInp);

    const tokWrap = document.createElement("div");
    tokWrap.style.cssText = "display:flex;flex-direction:column;gap:4px;";
    const tokLbl = document.createElement("label");
    tokLbl.textContent = "Local Hub Bearer Token (data/local_hub.json)";
    tokLbl.style.cssText = "font-size:11px;color:#94a3b8;";
    const tokInp = document.createElement("input");
    tokInp.type = "password";
    tokInp.value = initialToken || "";
    tokInp.placeholder = "loci_hub_... 붙여넣기";
    tokInp.style.cssText =
      "padding:7px 9px;border-radius:6px;border:1px solid #334155;background:#0b0d10;color:#f8fafc;font-family:monospace;font-size:12px;";
    tokWrap.append(tokLbl, tokInp);

    formBox.append(urlWrap, tokWrap);

    const statusLine = document.createElement("div");
    statusLine.style.cssText = "font-size:12px;color:#94a3b8;";
    statusLine.textContent = "토큰을 붙여넣고 '저장 후 실측 실행'을 누르십시오.";

    const pre = document.createElement("pre");
    pre.style.cssText =
      "margin:0;padding:12px;border-radius:8px;border:1px solid #1f2937;background:#111318;color:#d1fae5;font-size:11.5px;line-height:1.45;overflow:auto;max-height:58vh;white-space:pre-wrap;word-break:break-word;";
    pre.textContent = initialText || "실측 준비 중...";

    btnRun.addEventListener("click", async () => {
      statusLine.textContent = "실측 실행 중...";
      pre.textContent = "호출 중...";
      const txt = await runProbe(urlInp.value, tokInp.value);
      pre.textContent = txt;
      statusLine.textContent = "실측 완료 — '결과 JSON 복사'를 눌러 전달해 주십시오.";
    });

    btnCopy.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(lastReportText || pre.textContent || "");
        statusLine.textContent = "결과 JSON을 클립보드에 복사했습니다.";
      } catch {
        statusLine.textContent = "클립보드 복사에 실패했습니다. 아래 텍스트를 직접 복사하십시오.";
      }
    });

    btnClose.addEventListener("click", async () => {
      await api.hideContainer();
    });

    btnRow.append(btnRun, btnCopy, btnClose);
    head.append(title, btnRow);
    wrap.append(head, formBox, statusLine, pre);
    document.body.append(wrap);

    return { statusLine, pre, urlInp, tokInp };
  }

  async function openAndRun() {
    const savedUrl = String((await api.getArgument("hub_url")) || "http://127.0.0.1:8765").trim();
    const savedToken = String((await api.getArgument("hub_token")) || "").trim();
    const ui = renderPanel(savedUrl, savedToken, "실측 실행 중...");
    await api.showContainer("fullscreen");
    const txt = await runProbe(ui.urlInp.value, ui.tokInp.value);
    ui.pre.textContent = txt;
    ui.statusLine.textContent = savedToken
      ? "인증 포함 실측 완료 — 결과 JSON을 복사해 전달해 주십시오."
      : "1차 무인증 실측 완료 — 위 Token 칸에 토큰을 붙여넣고 '저장 후 실측 실행'을 누르십시오.";
  }

  try {
    const regSetting = await api.registerSetting(
      "Method of Loci 실측 실행",
      openAndRun,
      "⚡",
      "html",
      "loci-probe-setting"
    );
    if (regSetting && regSetting.id) uiIds.push(regSetting.id);
  } catch (err) {
    await api.log(`registerSetting failed: ${err}`);
  }

  try {
    const regBtn = await api.registerButton(
      {
        name: "Loci 실측",
        icon: "⚡",
        iconType: "html",
        location: "action",
        id: "loci-probe-btn",
      },
      openAndRun
    );
    if (regBtn && regBtn.id) uiIds.push(regBtn.id);
  } catch (err) {
    await api.log(`registerButton failed: ${err}`);
  }

  await api.onUnload(async () => {
    for (const id of uiIds) {
      try {
        await api.unregisterUIPart(id);
      } catch {}
    }
  });
})();
