(() => {
  "use strict";

  function safeGetStorage(store, key) {
    try {
      return store.getItem(key) || "";
    } catch {
      return "";
    }
  }

  function safeSetStorage(store, key, val) {
    try {
      if (val) store.setItem(key, val);
      else store.removeItem(key);
    } catch {
      // Ignore storage restriction
    }
  }

  let memoryVoterId = "";
  function getVoterId() {
    // Persist in localStorage (backed by server HttpOnly cookie) so refreshing or reopening
    // on the same phone/browser ALWAYS maps to the same 1 anonymous voter!
    let id =
      safeGetStorage(window.localStorage, "dana_voter_id") ||
      safeGetStorage(window.sessionStorage, "dana_voter_id") ||
      memoryVoterId;
    if (!id) {
      id = "v_" + Math.random().toString(36).slice(2, 10) + Date.now().toString(36);
    }
    memoryVoterId = id;
    safeSetStorage(window.localStorage, "dana_voter_id", id);
    safeSetStorage(window.sessionStorage, "dana_voter_id", id);
    return id;
  }

  function syncVoterIdFromServer(serverId) {
    if (!serverId) return;
    app.voterId = serverId;
    memoryVoterId = serverId;
    safeSetStorage(window.localStorage, "dana_voter_id", serverId);
    safeSetStorage(window.sessionStorage, "dana_voter_id", serverId);
  }

  function getHostToken() {
    return safeGetStorage(window.localStorage, "dana_host_token");
  }

  function setHostToken(tok) {
    safeSetStorage(window.localStorage, "dana_host_token", tok);
  }

  const FORTUNE_QUOTES_MAJORITY = [
    "“만장일치에 가까운 마음! 오늘 메뉴 선택은 후회 없는 대성공입니다.”",
    "“고민은 짧게, 미식은 깊게. 오늘 테이블의 웃음이 끊이지 않겠네요!”",
    "“모두의 입맛이 하나로 모인 날, 첫 입부터 박수가 나올 거예요.”",
  ];

  const FORTUNE_QUOTES_TIE = [
    "“팽팽한 동점을 뚫고 운명처럼 선택받은 오늘의 주인공입니다!”",
    "“웨이팅과 거리까지 완벽하게 계산된 최적의 미식 루트가 열렸어요.”",
    "“망설임 끝에 찾은 최고의 한 끼, 오늘의 선택이 신의 한 수가 됩니다!”",
  ];

  const app = {
    voterId: getVoterId(),
    state: null,
    draft: {
      mode: "fortune", // 'fortune' | 'poll'
      expectedCount: null,
      origin: null,
      maxRadiusKm: null,
      pollOptions: [
        { restaurant: "", menu: "" },
        { restaurant: "", menu: "" },
      ],
    },
    selectedPollIds: [],
    editingVote: false,
    voteFormHydratedRound: null,
    selectedCandIdx: 0,
    selectedRouteMode: null,
    routeOriginOverride: null,
    currentRouteData: null,
    leafletMap: null,
    leafletLayerGroup: null,
    setupPinMap: null,
    setupPinMarker: null,
    tileFailed: false,
    lastRoundRevealed: null,
    fortuneCracking: false,
    fortuneAutoTimer: null,
    fortuneShakeTimer: null,
    searchTimer: null,
    searchSeq: 0,
    searchAbort: null,
    routeSeq: 0,
    routeAbort: null,
    actionBusy: false,
    resetConfirmTimer: null,
    resetArmed: false,
    eventSource: null,
  };

  const $ = (id) => document.getElementById(id);

  let toastTimer = null;
  function showToast(msg) {
    const el = $("toast");
    if (!el) return;
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add("hidden"), 2500);
  }

  async function safeParseJson(res) {
    const text = await res.text();
    try {
      return text ? JSON.parse(text) : {};
    } catch {
      if (res.status === 502 || res.status === 503 || res.status === 504) {
        throw new Error("서버가 깨어나는 중이에요. 5초 후 다시 시도해 주세요!");
      }
      throw new Error(`서버 응답 오류 (${res.status})`);
    }
  }

  async function apiGet(url, signal) {
    const res = await fetch(url, { cache: "no-store", credentials: "same-origin", signal });
    const data = await safeParseJson(res);
    if (!res.ok) throw new Error(data.error || "요청 처리에 실패했어요.");
    return data;
  }

  async function apiPost(url, body = {}) {
    const res = await fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await safeParseJson(res);
    if (!res.ok) throw new Error(data.error || "요청 처리에 실패했어요.");
    return data;
  }

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  // ---- Top Header Badge ----
  function updateHeaderBadge(state) {
    const pill = $("status-pill");
    if (state.status === "setup") {
      pill.textContent = "테이블 세팅";
      pill.className = "ct-live-badge";
    } else if (state.status === "voting") {
      const label = state.mode === "poll" ? "투표 진행" : "익명 픽";
      pill.textContent = `${label} ${state.submission_count}/${state.expected_count}`;
      pill.className = "ct-live-badge voting";
    } else {
      pill.textContent = "오늘의 픽 확정";
      pill.className = "ct-live-badge done";
    }
  }

  // ---- Choice Slot Visibility (Up to 3 restaurants per voter) ----
  function syncChoiceSlotsUI() {
    const slot2Open = !$("choice-block-2").classList.contains("hidden");
    const slot3Open = !$("choice-block-3").classList.contains("hidden");
    const addWrap = $("add-slot-wrap");
    const addLabel = $("add-slot-label");

    if (slot2Open && slot3Open) {
      addWrap.classList.add("hidden");
    } else {
      addWrap.classList.remove("hidden");
      const openCount = 1 + (slot2Open ? 1 : 0) + (slot3Open ? 1 : 0);
      addLabel.textContent = `+ 후보 식당 추가하기 (${openCount}/3곳 · 최대 3곳)`;
    }
  }

  function resetChoiceSlotsUI() {
    $("vote-form").reset();
    $("choice-block-2").classList.add("hidden");
    $("choice-block-3").classList.add("hidden");
    syncChoiceSlotsUI();
  }

  function hydrateVoteFormFromSubmission(mySub) {
    const choices = (mySub && mySub.choices) || [];
    const c1 = choices[0] || {};
    const c2 = choices[1] || null;
    const c3 = choices[2] || null;

    $("input-restaurant-1").value = c1.restaurant || "";
    $("input-menu-1").value = c1.menu || "";

    if (c2 && c2.restaurant) {
      $("choice-block-2").classList.remove("hidden");
      $("input-restaurant-2").value = c2.restaurant || "";
      $("input-menu-2").value = c2.menu || "";
    } else {
      $("choice-block-2").classList.add("hidden");
      $("input-restaurant-2").value = "";
      $("input-menu-2").value = "";
    }

    if (c3 && c3.restaurant) {
      $("choice-block-3").classList.remove("hidden");
      $("input-restaurant-3").value = c3.restaurant || "";
      $("input-menu-3").value = c3.menu || "";
    } else {
      $("choice-block-3").classList.add("hidden");
      $("input-restaurant-3").value = "";
      $("input-menu-3").value = "";
    }
    syncChoiceSlotsUI();
  }

  // ---- Setup View ----
  // ---- Setup Interactive Pinpoint Map ----
  function renderSetupPinMap(origin) {
    const wrap = $("setup-pin-map-wrap");
    if (!origin || typeof window.L === "undefined") {
      wrap.classList.add("hidden");
      return;
    }
    wrap.classList.remove("hidden");

    if (!app.setupPinMap) {
      app.setupPinMap = L.map("setup-pin-map", { zoomControl: true, attributionControl: false });
      L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", { maxZoom: 19 }).addTo(app.setupPinMap);

      app.setupPinMap.on("click", (ev) => {
        updateOriginFromPin(ev.latlng.lat, ev.latlng.lng);
      });
    }

    if (!app.setupPinMarker) {
      app.setupPinMarker = L.marker([origin.lat, origin.lng], { draggable: true }).addTo(app.setupPinMap);
      app.setupPinMarker.on("dragend", () => {
        const ll = app.setupPinMarker.getLatLng();
        updateOriginFromPin(ll.lat, ll.lng);
      });
    } else {
      app.setupPinMarker.setLatLng([origin.lat, origin.lng]);
    }

    requestAnimationFrame(() => {
      setTimeout(() => {
        if (app.setupPinMap) {
          app.setupPinMap.invalidateSize();
          app.setupPinMap.setView([origin.lat, origin.lng], 17);
        }
      }, 60);
    });
  }

  async function updateOriginFromPin(lat, lng) {
    if (app.setupPinMarker) app.setupPinMarker.setLatLng([lat, lng]);
    try {
      const info = await apiGet(`/api/locations/reverse?lat=${lat}&lng=${lng}`);
      app.draft.origin = { name: info.name, lat, lng };
      $("location-search-input").value = info.name;
      syncSetupUI();
      showToast(`정밀 위치 지정: ${info.name}`);
    } catch {
      app.draft.origin = { name: `지정 위치 (${lat.toFixed(4)}, ${lng.toFixed(4)})`, lat, lng };
      syncSetupUI();
    }
  }

  // ---- Reusable Nearby Restaurant Autocomplete Attacher (works in BOTH modes!) ----
  function attachRestaurantAutocomplete(inputEl, dropdownEl, onSelectValue) {
    if (!inputEl || !dropdownEl || inputEl.dataset.acBound === "1") return;
    inputEl.dataset.acBound = "1";
    let timer = null;
    let seq = 0;
    let ctrl = null;

    inputEl.addEventListener("input", () => {
      clearTimeout(timer);
      const q = inputEl.value.trim();
      if (q.length < 1) {
        dropdownEl.classList.add("hidden");
        return;
      }
      const mySeq = ++seq;
      timer = setTimeout(async () => {
        if (ctrl) ctrl.abort();
        ctrl = new AbortController();
        try {
          const origin =
            (app.state && app.state.status === "voting" && app.state.origin_lat != null)
              ? {
                  lat: app.state.origin_lat,
                  lng: app.state.origin_lng,
                  name: app.state.origin_name || "",
                  radius: app.state.max_radius_km || 2.0,
                }
              : {
                  lat: app.draft.origin ? app.draft.origin.lat : "",
                  lng: app.draft.origin ? app.draft.origin.lng : "",
                  name: app.draft.origin ? app.draft.origin.name : "",
                  radius: app.draft.maxRadiusKm || 2.0,
                };

          const params = new URLSearchParams({ q, radius_km: String(origin.radius || 2.0) });
          if (origin.lat !== "" && origin.lng !== "") {
            params.set("lat", String(origin.lat));
            params.set("lng", String(origin.lng));
          }
          if (origin.name) params.set("origin_name", origin.name);

          const data = await apiGet(`/api/restaurants/search?${params.toString()}`, ctrl.signal);
          if (mySeq !== seq) return;
          const items = data.results || [];
          if (!items.length) {
            dropdownEl.classList.add("hidden");
            return;
          }
          dropdownEl.innerHTML = items
            .map(
              (it, idx) => `
              <button type="button" class="ct-ac-item" data-idx="${idx}">
                <div>
                  <div class="ct-ac-name">${escapeHtml(it.name)}</div>
                  <div class="ct-ac-meta">${escapeHtml(it.category || "음식점")}${it.address ? ` · ${escapeHtml(it.address)}` : ""}</div>
                </div>
                ${it.distance_label ? `<span class="ct-ac-dist">${escapeHtml(it.distance_label)}</span>` : ""}
              </button>`
            )
            .join("");

          dropdownEl.querySelectorAll(".ct-ac-item").forEach((btn) => {
            btn.addEventListener("mousedown", (ev) => {
              // mousedown fires before blur so selection never gets lost
              ev.preventDefault();
              const chosen = items[Number(btn.dataset.idx)];
              if (!chosen) return;
              inputEl.value = chosen.name;
              dropdownEl.classList.add("hidden");
              if (onSelectValue) onSelectValue(chosen.name);
            });
          });
          dropdownEl.classList.remove("hidden");
        } catch (err) {
          if (err && err.name === "AbortError") return;
          dropdownEl.classList.add("hidden");
        }
      }, 380);
    });

    inputEl.addEventListener("blur", () => {
      setTimeout(() => dropdownEl.classList.add("hidden"), 150);
    });
  }

  // ---- Poll Setup Options Renderer (2~5 options in Setup when mode === 'poll') ----
  function renderPollSetupOptions() {
    const listEl = $("poll-setup-list");
    listEl.innerHTML = "";
    const opts = app.draft.pollOptions;

    opts.forEach((opt, idx) => {
      const box = document.createElement("div");
      box.className = "ct-pick-box";
      const canRemove = opts.length > 2;
      box.innerHTML = `
        <div class="ct-pick-header">
          <span class="ct-pick-badge ${idx === 0 ? "" : "dark"}">후보 0${idx + 1}</span>
          ${canRemove ? `<button type="button" class="ct-pick-remove" data-rm="${idx}">삭제</button>` : `<span class="ct-pick-req">필수</span>`}
        </div>
        <div class="ct-field-group">
          <div class="ct-ac-wrap">
            <input
              type="text"
              class="ct-input poll-opt-rest"
              data-idx="${idx}"
              value="${escapeHtml(opt.restaurant)}"
              placeholder="식당명 검색 또는 직접 입력"
              maxlength="50"
              autocomplete="off"
            />
            <div class="ct-ac-dropdown hidden"></div>
          </div>
          <input
            type="text"
            class="ct-input poll-opt-menu"
            data-idx="${idx}"
            value="${escapeHtml(opt.menu)}"
            placeholder="대표/추천 메뉴 (선택)"
            maxlength="50"
          />
        </div>
      `;

      const restInput = box.querySelector(".poll-opt-rest");
      const menuInput = box.querySelector(".poll-opt-menu");
      const acDrop = box.querySelector(".ct-ac-dropdown");

      restInput.addEventListener("input", () => {
        app.draft.pollOptions[idx].restaurant = restInput.value;
        syncSetupReadyState();
      });
      menuInput.addEventListener("input", () => {
        app.draft.pollOptions[idx].menu = menuInput.value;
      });
      attachRestaurantAutocomplete(restInput, acDrop, (pickedName) => {
        app.draft.pollOptions[idx].restaurant = pickedName;
        syncSetupReadyState();
      });

      const rmBtn = box.querySelector("[data-rm]");
      if (rmBtn) {
        rmBtn.addEventListener("click", () => {
          app.draft.pollOptions.splice(idx, 1);
          renderPollSetupOptions();
          syncSetupReadyState();
        });
      }

      listEl.appendChild(box);
    });

    const addBtn = $("btn-add-poll-opt");
    if (opts.length >= 5) {
      addBtn.classList.add("hidden");
    } else {
      addBtn.classList.remove("hidden");
      addBtn.textContent = `+ 투표 후보 추가하기 (${opts.length}/5개 · 최대 5개)`;
    }
    syncSetupReadyState();
  }

  function syncSetupReadyState() {
    const { mode, expectedCount, origin, maxRadiusKm, pollOptions } = app.draft;
    const validPollOpts = (pollOptions || []).filter((o) => (o.restaurant || "").trim().length > 0);
    const pollTag = $("poll-opt-count-tag");
    if (pollTag) pollTag.textContent = `${validPollOpts.length}/5개`;

    const pollReady = mode !== "poll" || validPollOpts.length >= 2;
    const ready = Boolean(expectedCount && origin && maxRadiusKm && pollReady);
    $("btn-start-session").disabled = !ready;

    if (mode === "poll" && expectedCount && origin && maxRadiusKm && !pollReady) {
      $("setup-hint").textContent = "투표 모드에서는 후보 식당을 최소 2개 이상 입력해 주세요.";
    } else if (ready) {
      $("setup-hint").textContent =
        mode === "poll"
          ? `${origin.name} · 반경 ${maxRadiusKm}km · 후보 ${validPollOpts.length}개로 투표 모드 시작!`
          : `${origin.name} · 반경 ${maxRadiusKm}km · ${expectedCount}명 포츈쿠키 모드 준비 완료!`;
    } else {
      $("setup-hint").textContent = "인원, 출발 위치, 이동 반경을 모두 선택해 주세요.";
    }
  }

  function clearSetupDraft() {
    app.draft.mode = "fortune";
    app.draft.expectedCount = null;
    app.draft.origin = null;
    app.draft.maxRadiusKm = null;
    app.draft.pollOptions = [
      { restaurant: "", menu: "" },
      { restaurant: "", menu: "" },
    ];
    $("location-search-input").value = "";
    $("location-results").classList.add("hidden");
    $("setup-pin-map-wrap").classList.add("hidden");
    $("radius-slider").value = "1.5";
    renderPollSetupOptions();
    syncSetupUI();
  }

  function syncSetupUI() {
    const { mode, expectedCount, origin, maxRadiusKm } = app.draft;

    document.querySelectorAll("#setup-mode-picker .ct-mode-card").forEach((btn) => {
      const isAct = btn.dataset.mode === mode;
      btn.classList.toggle("active", isAct);
      const chk = btn.querySelector(".ct-mode-check");
      if (chk) chk.textContent = isAct ? "선택됨" : "선택";
    });
    $("poll-setup-card").classList.toggle("hidden", mode !== "poll");

    const countDisp = $("setup-count-display");
    if (expectedCount) {
      countDisp.textContent = `${expectedCount}명`;
      countDisp.classList.remove("empty");
    } else {
      countDisp.textContent = "미선택";
      countDisp.classList.add("empty");
    }
    document.querySelectorAll("#count-chips .ct-chip").forEach((btn) => {
      btn.classList.toggle("active", Number(btn.dataset.count) === expectedCount);
    });

    const locBox = $("selected-location-pill");
    if (origin) {
      locBox.classList.remove("hidden");
      $("selected-loc-name").textContent = origin.name;
      $("selected-loc-coords").textContent = `정밀 좌표: ${origin.name} (${origin.lat.toFixed(5)}, ${origin.lng.toFixed(5)})`;
      renderSetupPinMap(origin);
    } else {
      locBox.classList.add("hidden");
      $("setup-pin-map-wrap").classList.add("hidden");
      $("selected-loc-coords").textContent = "거리 비교 및 실제 정류장·택시 요금 계산의 정확한 출발점으로 반영됩니다.";
    }
    document.querySelectorAll("#preset-location-chips .ct-chip").forEach((btn) => {
      btn.classList.toggle("active", Boolean(origin && origin.name === btn.dataset.loc));
    });

    const radDisp = $("setup-radius-display");
    if (maxRadiusKm) {
      radDisp.textContent = `${maxRadiusKm}km 이내`;
      radDisp.classList.remove("empty");
      $("radius-slider").value = String(maxRadiusKm);
    } else {
      radDisp.textContent = "미선택";
      radDisp.classList.add("empty");
    }
    document.querySelectorAll("#radius-chips .ct-chip").forEach((btn) => {
      btn.classList.toggle("active", Number(btn.dataset.radius) === Number(maxRadiusKm));
    });

    syncSetupReadyState();
  }

  async function resolveLocationQuery(keyword, silent = false) {
    const q = (keyword || "").trim();
    if (!q) return false;
    try {
      const data = await apiGet(`/api/locations/search?q=${encodeURIComponent(q)}`);
      if (data.results && data.results.length > 0) {
        const hit = data.results[0];
        app.draft.origin = { name: hit.name, lat: hit.lat, lng: hit.lng };
        $("location-search-input").value = hit.name;
        $("location-results").classList.add("hidden");
        syncSetupUI();
        return true;
      }
      if (!silent) showToast("일치하는 지역을 찾지 못했어요.");
    } catch {
      if (!silent) showToast("위치 검색에 실패했어요.");
    }
    return false;
  }

  function detectGpsLocation(onSuccess) {
    if (!navigator.geolocation) {
      showToast("이 브라우저는 위치 감지를 지원하지 않아요. 검색창을 이용해 주세요.");
      return;
    }
    const gpsLabel = $("gps-btn-text");
    if (gpsLabel) gpsLabel.textContent = "현재 위치를 확인하고 있어요...";
    navigator.geolocation.getCurrentPosition(
      async (pos) => {
        if (gpsLabel) gpsLabel.textContent = "현재 위치로 자동 설정하기";
        const lat = pos.coords.latitude;
        const lng = pos.coords.longitude;
        try {
          const info = await apiGet(`/api/locations/reverse?lat=${lat}&lng=${lng}`);
          onSuccess({ name: info.name, lat, lng });
        } catch {
          onSuccess({ name: "내 주변", lat, lng });
        }
      },
      () => {
        if (gpsLabel) gpsLabel.textContent = "현재 위치로 자동 설정하기";
        showToast("위치 권한이 거부되었어요. 역 이름이나 동네로 검색해 주세요.");
      },
      { enableHighAccuracy: true, timeout: 8000, maximumAge: 0 }
    );
  }

  // ---- Voting View ----
  function renderVotingView(state) {
    $("voting-origin").textContent = state.origin_name || "-";
    $("voting-radius").textContent = state.max_radius_km || "-";
    $("voting-submitted-num").textContent = state.submission_count;
    $("voting-expected-num").textContent = state.expected_count;

    const pct = Math.min(100, Math.round((state.submission_count / Math.max(1, state.expected_count)) * 100));
    $("voting-progress-fill").style.width = `${pct}%`;

    const dotsWrap = $("voter-dots");
    dotsWrap.innerHTML = "";
    const totalDots = Math.max(state.expected_count, state.submission_count);
    for (let i = 0; i < totalDots; i++) {
      const dot = document.createElement("span");
      dot.className = "ct-voter-dot" + (i < state.submission_count ? " done" : "");
      dot.textContent = i < state.submission_count ? "✓" : String(i + 1);
      dotsWrap.appendChild(dot);
    }

    const mySub = state.my_submission;
    const isPoll = state.mode === "poll";

    if (mySub && !app.editingVote) {
      $("vote-form-card").classList.add("hidden");
      $("poll-vote-card").classList.add("hidden");
      $("vote-submitted-card").classList.remove("hidden");
      const preview = $("my-submitted-preview");
      preview.innerHTML = mySub.choices
        .map(
          (c, i) => `
          <div class="ct-my-pick-row">
            <span class="ct-my-pick-name">PICK 0${i + 1} · ${escapeHtml(c.restaurant)}</span>
            <span class="ct-my-pick-menu">${escapeHtml(c.menu || "메뉴 자유")}</span>
          </div>`
        )
        .join("");
    } else if (isPoll) {
      $("vote-form-card").classList.add("hidden");
      $("vote-submitted-card").classList.add("hidden");
      $("poll-vote-card").classList.remove("hidden");

      if (mySub && app.editingVote && app.voteFormHydratedRound !== state.round_num) {
        app.selectedPollIds = mySub.choices
          .map((c) => c.option_id)
          .filter(Boolean)
          .slice(0, 2);
        app.voteFormHydratedRound = state.round_num;
      }

      const isFull = !mySub && state.submission_count >= state.expected_count;
      const container = $("poll-options-container");
      container.innerHTML = "";
      (state.poll_options || []).forEach((opt, idx) => {
        const selected = app.selectedPollIds.includes(opt.id);
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "ct-poll-choice-btn" + (selected ? " selected" : "");
        btn.disabled = isFull;
        btn.innerHTML = `
          <div class="ct-poll-choice-left">
            <span class="ct-poll-num">${idx + 1}</span>
            <div>
              <div class="ct-poll-rest">${escapeHtml(opt.restaurant)}</div>
              <div class="ct-poll-menu">${escapeHtml(opt.menu || "메뉴 현장 선택")}</div>
            </div>
          </div>
          <span class="ct-poll-check-circle">${selected ? "✓" : ""}</span>
        `;
        btn.addEventListener("click", () => {
          if (isFull) return;
          const pos = app.selectedPollIds.indexOf(opt.id);
          if (pos >= 0) {
            app.selectedPollIds.splice(pos, 1);
          } else {
            if (app.selectedPollIds.length >= 2) {
              showToast("최대 2개까지 선택할 수 있어요! 하나를 해제한 뒤 골라주세요.");
              return;
            }
            app.selectedPollIds.push(opt.id);
          }
          renderVotingView(app.state);
        });
        container.appendChild(btn);
      });

      $("poll-pick-counter").textContent = `${app.selectedPollIds.length}/2 선택`;
      const pollSubBtn = $("btn-submit-poll");
      pollSubBtn.disabled = isFull || app.selectedPollIds.length === 0;
      pollSubBtn.textContent = isFull
        ? `정원 ${state.expected_count}명이 모두 투표를 완료했어요`
        : (mySub ? "수정한 투표 저장하기" : "익명으로 투표 제출하기");
    } else {
      $("poll-vote-card").classList.add("hidden");
      $("vote-form-card").classList.remove("hidden");
      $("vote-submitted-card").classList.add("hidden");
      const isFull = !mySub && state.submission_count >= state.expected_count;
      const submitBtn = $("btn-submit-vote");
      submitBtn.disabled = isFull;
      submitBtn.textContent = isFull
        ? `정원 ${state.expected_count}명이 모두 제출을 완료했어요`
        : (mySub ? "수정한 픽 저장하기" : "익명으로 픽 제출하기");
      if (mySub && app.editingVote && app.voteFormHydratedRound !== state.round_num) {
        hydrateVoteFormFromSubmission(mySub);
        app.voteFormHydratedRound = state.round_num;
      } else {
        syncChoiceSlotsUI();
      }
    }

    const closeBtn = $("btn-close-vote");
    const closeLabel = $("close-vote-label");
    const actionWord = isPoll ? "최종 투표 결과 보기" : "포츈쿠키 열기";
    if (state.submission_count === 0) {
      closeLabel.textContent = "제출된 픽 대기 중 (1명 이상 필요)";
      closeBtn.disabled = true;
    } else if (state.submission_count >= state.expected_count) {
      closeLabel.textContent = `전원 제출 완료! ${actionWord} (${state.submission_count}명)`;
      closeBtn.disabled = false;
    } else {
      closeLabel.textContent = `지금 마감하고 ${actionWord} (${state.submission_count}/${state.expected_count}명)`;
      closeBtn.disabled = false;
    }
  }

  // ---- Fortune Cookie "짜잔!" Reveal Engine ----
  function closeFortuneCookieOverlay() {
    clearTimeout(app.fortuneAutoTimer);
    clearTimeout(app.fortuneShakeTimer);
    app.fortuneCracking = false;
    $("fortune-overlay").classList.add("hidden");
    if (app.leafletMap) {
      setTimeout(() => app.leafletMap.invalidateSize(), 60);
    }
  }

  function spawnFortuneConfetti() {
    const stage = $("fc-confetti-stage");
    stage.innerHTML = "";
    const colors = ["#ff3d00", "#ffd584", "#f5a623", "#ffffff", "#ff7547", "#00c48c"];
    for (let i = 0; i < 38; i++) {
      const el = document.createElement("span");
      el.className = "fc-confetti";
      const angle = (Math.PI * 2 * i) / 38 + (Math.random() - 0.5) * 0.35;
      const dist = 110 + Math.random() * 190;
      const tx = Math.cos(angle) * dist;
      const ty = Math.sin(angle) * dist + 40;
      const rot = Math.round((Math.random() - 0.5) * 620);
      el.style.left = "50%";
      el.style.top = "38%";
      el.style.background = colors[i % colors.length];
      el.style.setProperty("--tx", `${tx.toFixed(1)}px`);
      el.style.setProperty("--ty", `${ty.toFixed(1)}px`);
      el.style.setProperty("--rot", `${rot}deg`);
      stage.appendChild(el);
    }
  }

  function crackFortuneCookie() {
    const scene = $("fc-cookie-scene");
    if (app.fortuneCracking || scene.classList.contains("cracked")) return;
    app.fortuneCracking = true;
    clearTimeout(app.fortuneAutoTimer);

    scene.classList.add("shaking");
    app.fortuneShakeTimer = setTimeout(() => {
      scene.classList.remove("shaking");
      scene.classList.add("cracked");
      $("fc-pre-prompt").classList.add("hidden");
      $("fc-paper-slip").classList.remove("hidden");
      spawnFortuneConfetti();
    }, 340);
  }

  function openFortuneCookieReveal(result) {
    if (!result || result.all_closed || !result.winner || !result.winner.is_open) return;
    clearTimeout(app.fortuneAutoTimer);
    clearTimeout(app.fortuneShakeTimer);
    app.fortuneCracking = false;

    const winner = result.winner;
    const quotes = result.is_tie ? FORTUNE_QUOTES_TIE : FORTUNE_QUOTES_MAJORITY;
    const quoteIdx = (winner.name.length + winner.votes) % quotes.length;

    $("fc-slip-tag").textContent = result.is_tie ? "DESTINY TIE-BREAKER" : "TODAY'S LUCKY TABLE";
    $("fc-fortune-quote").textContent = quotes[quoteIdx];
    $("fc-winner-title").textContent = winner.name;
    $("fc-winner-sub").textContent = `${winner.category} · ${winner.status_label} · 대기 ${winner.wait_label} · ${winner.distance_label}`;

    const menusWrap = $("fc-winner-menus");
    if (winner.menus && winner.menus.length) {
      menusWrap.innerHTML = winner.menus
        .slice(0, 4)
        .map((m) => `<span class="ct-menu-chip">#${escapeHtml(m.name)}</span>`)
        .join("");
    } else {
      menusWrap.innerHTML = `<span class="ct-menu-chip">#오늘의추천메뉴</span>`;
    }

    const scene = $("fc-cookie-scene");
    scene.classList.remove("cracked", "shaking");
    $("fc-confetti-stage").innerHTML = "";
    $("fc-pre-prompt").classList.remove("hidden");
    $("fc-paper-slip").classList.add("hidden");
    $("fortune-overlay").classList.remove("hidden");

    // Auto-crack after 1.35s if untouched, or crack immediately when user taps the cookie!
    app.fortuneAutoTimer = setTimeout(() => {
      crackFortuneCookie();
    }, 1350);
  }

  // ---- Result & Route View ----
  function renderResultView(state) {
    const result = state.result;
    if (!result || result.empty || !result.candidates.length) return;

    const allClosed = Boolean(result.all_closed || !result.winner);

    if (allClosed) {
      $("all-closed-card").classList.remove("hidden");
      $("all-closed-summary").textContent = result.reason_summary;
      $("fortune-replay-bar").classList.add("hidden");
      $("winner-ticket-card").classList.add("hidden");
      $("route-section-card").classList.add("hidden");
      $("btn-next-rank").classList.add("hidden");

      const listEl = $("candidate-list");
      listEl.innerHTML = "";
      result.candidates.forEach((c) => {
        const div = document.createElement("div");
        div.className = "ct-rank-item excluded";
        div.innerHTML = `
          <div class="ct-rank-left">
            <span class="ct-rank-medal">-</span>
            <div>
              <div class="ct-rank-name">${escapeHtml(c.name)} <span class="ct-excluded-pill">제외 · ${escapeHtml(c.status_label)}</span></div>
              <div class="ct-rank-sub">
                ${escapeHtml(c.category)} · ${escapeHtml(c.hours_text)} · ${escapeHtml(c.holiday_text)}
              </div>
            </div>
          </div>
          <span class="ct-rank-votes">${c.votes}표</span>
        `;
        listEl.appendChild(div);
      });
      return;
    }

    $("all-closed-card").classList.add("hidden");
    $("fortune-replay-bar").classList.remove("hidden");
    $("winner-ticket-card").classList.remove("hidden");
    $("route-section-card").classList.remove("hidden");

    if (app.selectedCandIdx >= result.candidates.length) {
      app.selectedCandIdx = 0;
    }

    const activeCand = result.candidates[app.selectedCandIdx];
    const isWinner = app.selectedCandIdx === 0;

    if (!activeCand.is_open) {
      $("winner-rank-badge").textContent = `제외된 후보 (${activeCand.status_label})`;
    } else {
      $("winner-rank-badge").textContent = isWinner
        ? (result.is_tie ? "TIE-BREAKER · 최종 1위" : "TODAY'S PICK · 최종 1위")
        : `RANK ${activeCand.rank} · 영업 중 후보`;
    }
    $("winner-votes-badge").textContent = `${activeCand.votes}표`;
    $("winner-name").textContent =
      activeCand.branch_name && activeCand.branch_name !== activeCand.name
        ? `${activeCand.name} (${activeCand.branch_name})`
        : activeCand.name;
    $("winner-meta-line").textContent = `${activeCand.category} · ${activeCand.address}`;

    const menusEl = $("winner-menus");
    if (activeCand.menus && activeCand.menus.length) {
      menusEl.innerHTML = activeCand.menus
        .map(
          (m) =>
            `<span class="ct-menu-chip">#${escapeHtml(m.name)}${m.count > 1 ? ` ×${m.count}` : ""}</span>`
        )
        .join("");
    } else {
      menusEl.innerHTML = `<span class="ct-menu-chip">#메뉴 현장 선택</span>`;
    }

    const openEl = $("metric-open");
    openEl.textContent = activeCand.status_label;
    openEl.className = "ct-spec-val " + (activeCand.is_open ? "open" : "closed");

    const waitEl = $("metric-wait");
    waitEl.textContent = activeCand.is_open ? activeCand.wait_label : "방문 불가";
    waitEl.className =
      "ct-spec-val" +
      (activeCand.waiting_cutoff_likely || activeCand.wait_minutes >= 30 || !activeCand.is_open ? " warn" : "");

    const distEl = $("metric-dist");
    distEl.textContent = `${activeCand.distance_label} (${activeCand.walk_minutes}분)`;
    distEl.className = "ct-spec-val" + (activeCand.within_radius ? "" : " warn");

    $("winner-hours-row").textContent = `실시간 영업정보: ${activeCand.hours_text} · ${activeCand.holiday_text}${
      !activeCand.within_radius && result.max_radius_km
        ? ` · 설정 반경(${result.max_radius_km}km) 외 위치`
        : ""
    }`;

    const waitDetailEl = $("winner-wait-detail");
    if (activeCand.wait_detail && activeCand.is_open) {
      waitDetailEl.textContent = `대기 분석: ${activeCand.wait_detail}`;
      waitDetailEl.classList.remove("hidden");
    } else {
      waitDetailEl.classList.add("hidden");
    }

    const cutoffEl = $("cutoff-warning-box");
    if (activeCand.is_open && (activeCand.waiting_cutoff_likely || activeCand.early_cutoff_risk)) {
      cutoffEl.textContent = activeCand.waiting_cutoff_likely
        ? "⚠️ 웨이팅 조기마감 주의: 이 매장은 피크타임에 캐치테이블 원격 줄서기 및 현장 대기가 조기 마감되는 경우가 많습니다. 헛걸음하지 않도록 출발 전 아래 '캐치테이블 웨이팅' 버튼으로 마감 여부를 꼭 확인하세요!"
        : "💡 인기 웨이팅 매장: 대기 인원이 많아 오픈런 또는 캐치테이블 실시간 대기 확인을 권장합니다.";
      cutoffEl.classList.remove("hidden");
    } else {
      cutoffEl.classList.add("hidden");
    }

    $("reason-title").textContent = result.reason_title;
    $("reason-summary").textContent = result.reason_summary;
    $("reason-breakdown").innerHTML = (result.tie_breakdown || [])
      .map((line) => `<li>${escapeHtml(line)}</li>`)
      .join("");

    $("link-naver-place").href = activeCand.naver_url;
    $("link-kakao-place").href =
      activeCand.kakao_url || `https://map.kakao.com/?q=${encodeURIComponent(activeCand.name)}`;
    $("link-catchtable").href = activeCand.catchtable_url;
    $("naver-query-caption").textContent = `'${activeCand.branch_name || activeCand.search_query || activeCand.name}' 네이버 플레이스 직결`;
    $("data-source-note").textContent = activeCand.data_source_label;

    const openCount = result.candidates.filter((c) => c.is_open).length;
    const nextBtn = $("btn-next-rank");
    if (openCount > 1) {
      nextBtn.classList.remove("hidden");
      const nextOpenIdx = (app.selectedCandIdx + 1) % openCount;
      nextBtn.textContent = `영업 중 ${nextOpenIdx + 1}위 보기 →`;
    } else {
      nextBtn.classList.add("hidden");
    }

    const listEl = $("candidate-list");
    listEl.innerHTML = "";
    result.candidates.forEach((c, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className =
        "ct-rank-item" +
        (idx === 0 && c.is_open ? " rank-1" : "") +
        (!c.is_open ? " excluded" : "") +
        (idx === app.selectedCandIdx ? " selected" : "");
      const radiusText = !c.within_radius && result.max_radius_km ? " · 반경 초과" : "";
      const aliasText = c.aliases && c.aliases.length > 1 ? ` · 통합(${c.aliases.join(", ")})` : "";
      const exPill = !c.is_open
        ? `<span class="ct-excluded-pill">방문 불가 제외 · ${escapeHtml(c.status_label)}</span>`
        : c.waiting_cutoff_likely
        ? `<span class="ct-excluded-pill">웨이팅 마감 주의</span>`
        : "";

      btn.innerHTML = `
        <div class="ct-rank-left">
          <span class="ct-rank-medal">${c.is_open ? c.rank : "✕"}</span>
          <div>
            <div class="ct-rank-name">${escapeHtml(c.name)} ${exPill}</div>
            <div class="ct-rank-sub">
              ${escapeHtml(c.category)} · ${escapeHtml(c.hours_text)}${c.is_open ? ` · 대기 ${escapeHtml(c.wait_label)}` : ""} · ${escapeHtml(c.distance_label)}${escapeHtml(radiusText)}${escapeHtml(aliasText)}
            </div>
          </div>
        </div>
        <span class="ct-rank-votes">${c.votes}표</span>
      `;
      btn.addEventListener("click", () => {
        if (app.selectedCandIdx === idx) return;
        app.selectedCandIdx = idx;
        renderResultView(app.state);
      });
      listEl.appendChild(btn);
    });

    loadAndRenderRoute(activeCand, result.origin, result.max_radius_km);
  }

  async function loadAndRenderRoute(destCand, defaultOrigin, maxRadiusKm) {
    const origin = app.routeOriginOverride || defaultOrigin;
    const seq = ++app.routeSeq;
    if (app.routeAbort) app.routeAbort.abort();
    app.routeAbort = new AbortController();

    $("route-origin-label").textContent = `${origin.name} → ${destCand.name}`;
    $("route-summary-bar").textContent = "최적 경로를 불러오는 중...";

    try {
      const params = new URLSearchParams({
        origin_lat: origin.lat,
        origin_lng: origin.lng,
        origin_name: origin.name,
        dest_lat: destCand.lat,
        dest_lng: destCand.lng,
        dest_name: destCand.name,
        pax: String(app.state?.expected_count || 4),
      });
      const routeData = await apiGet(`/api/route?${params.toString()}`, app.routeAbort.signal);
      if (seq !== app.routeSeq) return;

      app.currentRouteData = routeData;
      $("route-origin-label").textContent = `${routeData.origin.name} → ${destCand.branch_name || destCand.name}`;

      $("eta-walk").textContent = `${routeData.modes.walk.duration_minutes}분`;
      $("eta-transit").textContent = routeData.modes.transit.service_ended
        ? "운행종료"
        : `${routeData.modes.transit.duration_minutes}분`;
      $("eta-taxi").textContent = routeData.modes.taxi
        ? `${routeData.modes.taxi.duration_minutes}분`
        : `${routeData.modes.drive.duration_minutes}분`;
      $("eta-drive").textContent = `${routeData.modes.drive.duration_minutes}분`;

      if (!app.selectedRouteMode) {
        app.selectedRouteMode = routeData.recommended_mode || "transit";
      }

      $("link-naver-dir").href = routeData.deeplinks.naver_directions;
      $("link-kakao-dir").href = routeData.deeplinks.kakao_directions;

      renderRouteModeVisual(routeData, maxRadiusKm);
    } catch (err) {
      if (err && err.name === "AbortError") return;
      if (seq === app.routeSeq) {
        $("route-summary-bar").textContent = "경로 정보를 불러오지 못했어요.";
      }
    }
  }

  function renderTaxiDetailPanel(routeData, activeMode) {
    const panel = $("taxi-detail-panel");
    const taxi = routeData.modes.taxi;
    if (!taxi || !taxi.fare) {
      panel.classList.add("hidden");
      return;
    }
    const f = taxi.fare;

    if (activeMode !== "taxi") {
      // Show compact taxi callout when buses are ended/last-bus warning OR on walk/transit/drive tabs
      panel.classList.remove("hidden");
      panel.innerHTML = `
        <button type="button" class="ct-taxi-quick-strip" id="btn-expand-taxi">
          <span class="ct-taxi-quick-txt">
            <strong>🚕 카카오T 택시</strong> · 예상 <strong>${escapeHtml(f.fare_text)}</strong> (${escapeHtml(f.passenger_note)})
          </span>
          <span class="ct-taxi-quick-cta">요금 상세 →</span>
        </button>
      `;
      $("btn-expand-taxi").addEventListener("click", () => {
        app.selectedRouteMode = "taxi";
        renderRouteModeVisual(routeData, app.state?.result?.max_radius_km);
      });
      return;
    }

    panel.classList.remove("hidden");
    panel.innerHTML = `
      <div class="ct-taxi-card">
        <div class="ct-taxi-top">
          <span class="ct-kakaot-badge">KAKAO T 중형택시 기준</span>
          <span class="ct-traffic-pill">${escapeHtml(f.traffic_label)}</span>
        </div>
        <div class="ct-taxi-main">
          <span class="ct-taxi-fare">${escapeHtml(f.fare_text)}</span>
          <span class="ct-taxi-range">예상 범위 ${escapeHtml(f.fare_range_text)}</span>
        </div>
        <div class="ct-taxi-surcharge">${escapeHtml(f.surcharge_label)} · 예상 호출 대기 약 ${taxi.pickup_Wait_minutes || 2}분</div>
        <div class="ct-taxi-split-box">
          👥 ${escapeHtml(f.passenger_note)}
        </div>
      </div>
    `;
  }

  function renderTransitDetailPanel(routeData, activeMode) {
    const panel = $("transit-detail-panel");
    const transit = routeData.modes.transit;
    const options = (transit && transit.options) || [];
    if (!options.length) {
      panel.classList.add("hidden");
      return;
    }

    panel.classList.remove("hidden");

    if (activeMode !== "transit") {
      if (transit.service_ended) {
        panel.innerHTML = `
          <button type="button" class="ct-transit-strip" id="btn-expand-transit">
            <span class="ct-transit-strip-txt">
              <strong>🌙 심야 대중교통</strong> · 일반 버스·지하철 운행 종료 시간대입니다 (주간 정류장 노선 참고)
            </span>
            <span class="ct-transit-strip-cta">확인 →</span>
          </button>
        `;
      } else {
        const opt1 = options[0];
        const opt2 = options[1];
        const altText = opt2 ? ` / ${opt2.headline}` : "";
        panel.innerHTML = `
          <button type="button" class="ct-transit-strip" id="btn-expand-transit">
            <span class="ct-transit-strip-txt">
              <strong>🚌 대중교통</strong> · ${escapeHtml(opt1.headline)}${escapeHtml(altText)}
            </span>
            <span class="ct-transit-strip-cta">정류장 보기 →</span>
          </button>
        `;
      }
      $("btn-expand-transit").addEventListener("click", () => {
        app.selectedRouteMode = "transit";
        renderRouteModeVisual(routeData, app.state?.result?.max_radius_km);
      });
      return;
    }

    const bannerHtml = transit.schedule_banner
      ? `<div class="ct-night-schedule-alert">${escapeHtml(transit.schedule_banner)}</div>`
      : "";

    const cardsHtml = options
      .map((opt, idx) => {
        const stepsHtml = (opt.steps || [])
          .map((st) => {
            const endedCls = opt.service_ended || (st.arrival_text && st.arrival_text.includes("종료")) ? " ended" : "";
            const arrHtml = st.arrival_text
              ? `<span class="ct-arr-pill${endedCls}">${escapeHtml(st.arrival_text)}</span>`
              : "";
            const subHtml = st.detail
              ? `<div class="ct-transit-step-sub">${escapeHtml(st.detail)}</div>`
              : "";
            return `
              <div class="ct-transit-step">
                <div class="ct-transit-step-top">
                  <span class="ct-line-pill" style="background:${escapeHtml(st.badge_color || "#15171c")}">${escapeHtml(st.badge)}</span>
                  ${arrHtml}
                </div>
                <div class="ct-transit-step-title">${escapeHtml(st.title)}</div>
                ${subHtml}
              </div>
            `;
          })
          .join("");

        return `
          <div class="ct-transit-card ${idx > 0 ? "alt" : ""}">
            <div class="ct-transit-head">
              <span class="ct-transit-tag">${escapeHtml(opt.badge)}</span>
              <span class="ct-transit-meta">약 ${opt.total_minutes}분 · ${escapeHtml(opt.fare_text || "")}</span>
            </div>
            <div class="ct-transit-headline">${escapeHtml(opt.headline)}</div>
            <div class="ct-transit-steps">${stepsHtml}</div>
          </div>
        `;
      })
      .join("");

    const footnote = transit.is_live_stops
      ? "현재 좌표 반경 내 실제 버스정류장 및 경유 노선 매칭 기준"
      : "권역 버스 노선 기준 · 아래 길찾기에서 실시간 버스 위치 확인";

    panel.innerHTML = `${bannerHtml}${cardsHtml}<div class="ct-transit-foot">${escapeHtml(footnote)}</div>`;
  }

  function renderRouteModeVisual(routeData, maxRadiusKm) {
    const mode = (routeData.modes[app.selectedRouteMode] ? app.selectedRouteMode : "walk");
    const m = routeData.modes[mode];
    const modeNames = { walk: "도보", transit: "대중교통", taxi: "카카오T 택시", drive: "자차" };

    document.querySelectorAll("#route-mode-tabs .ct-mode-tab").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.mode === mode);
    });

    const distStr =
      m.distance_meters < 1000
        ? `${m.distance_meters}m`
        : `${(m.distance_meters / 1000).toFixed(1)}km`;
    const recTag = routeData.recommended_mode === mode ? " · 추천 이동수단" : "";
    const fareExtra = mode === "taxi" && m.fare ? ` · 예상 ${m.fare.fare_text}` : "";
    const endedExtra = mode === "transit" && m.service_ended ? " · 심야 운행 종료" : "";
    $("route-summary-bar").textContent = `${modeNames[mode]} 약 ${m.duration_minutes}분 · 총 ${distStr}${fareExtra}${endedExtra}${recTag}`;

    renderTaxiDetailPanel(routeData, mode);
    renderTransitDetailPanel(routeData, mode);
    renderMapCanvas(routeData, m, maxRadiusKm);
  }

  function renderMapCanvas(routeData, modeObj, maxRadiusKm) {
    const mapDiv = $("route-map");
    const svgEl = $("fallback-map-svg");

    const hasLeaflet = typeof window.L !== "undefined" && !app.tileFailed;
    if (!hasLeaflet) {
      mapDiv.classList.add("hidden");
      svgEl.classList.remove("hidden");
      drawFallbackSvgMap(svgEl, routeData, modeObj);
      return;
    }

    mapDiv.classList.remove("hidden");
    svgEl.classList.add("hidden");

    if (!app.leafletMap) {
      app.leafletMap = L.map("route-map", { zoomControl: true, attributionControl: true });
      const tiles = L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
        maxZoom: 19,
        attribution: "&copy; OpenStreetMap",
      });
      let errCount = 0;
      tiles.on("tileerror", () => {
        errCount++;
        if (errCount >= 3) {
          app.tileFailed = true;
          mapDiv.classList.add("hidden");
          svgEl.classList.remove("hidden");
          if (app.currentRouteData) {
            const curM = app.currentRouteData.modes[app.selectedRouteMode || "walk"];
            drawFallbackSvgMap(svgEl, app.currentRouteData, curM);
          }
        }
      });
      tiles.addTo(app.leafletMap);
      app.leafletLayerGroup = L.layerGroup().addTo(app.leafletMap);

      if (typeof ResizeObserver !== "undefined") {
        const ro = new ResizeObserver(() => {
          if (app.leafletMap) app.leafletMap.invalidateSize();
        });
        ro.observe(mapDiv);
      }
    }

    app.leafletLayerGroup.clearLayers();

    const o = routeData.origin;
    const d = routeData.destination;

    if (maxRadiusKm) {
      L.circle([o.lat, o.lng], {
        radius: Number(maxRadiusKm) * 1000,
        color: "#ff3d00",
        weight: 1.3,
        dashArray: "5 5",
        fillColor: "#ff3d00",
        fillOpacity: 0.04,
      }).addTo(app.leafletLayerGroup);
    }

    const polyColor = app.selectedRouteMode === "transit" ? "#2563eb" : (app.selectedRouteMode === "taxi" ? "#d97706" : "#ff3d00");
    const poly = L.polyline(modeObj.geometry, {
      color: polyColor,
      weight: 5,
      opacity: 0.92,
      dashArray: app.selectedRouteMode === "walk" ? "8 7" : null,
    }).addTo(app.leafletLayerGroup);

    L.circleMarker([o.lat, o.lng], {
      radius: 7.5,
      color: "#ffffff",
      weight: 2.5,
      fillColor: "#15171c",
      fillOpacity: 1,
    })
      .bindPopup(`<strong>출발</strong><br>${escapeHtml(o.name)}`)
      .addTo(app.leafletLayerGroup);

    const destMarker = L.circleMarker([d.lat, d.lng], {
      radius: 8.5,
      color: "#ffffff",
      weight: 2.5,
      fillColor: "#ff3d00",
      fillOpacity: 1,
    })
      .bindPopup(`<strong>도착</strong><br>${escapeHtml(d.name)}`)
      .addTo(app.leafletLayerGroup);

    requestAnimationFrame(() => {
      setTimeout(() => {
        if (app.leafletMap) {
          app.leafletMap.invalidateSize();
          const bounds = L.latLngBounds([
            [o.lat, o.lng],
            [d.lat, d.lng],
          ]).extend(poly.getBounds());
          app.leafletMap.fitBounds(bounds, { padding: [34, 34] });
          destMarker.openPopup();
        }
      }, 80);
    });
  }

  function drawFallbackSvgMap(svgEl, routeData, modeObj) {
    const pts = modeObj.geometry || [
      [routeData.origin.lat, routeData.origin.lng],
      [routeData.destination.lat, routeData.destination.lng],
    ];
    const lats = pts.map((p) => p[0]);
    const lngs = pts.map((p) => p[1]);
    const minLat = Math.min(...lats);
    const maxLat = Math.max(...lats);
    const minLng = Math.min(...lngs);
    const maxLng = Math.max(...lngs);
    const spanLat = Math.max(0.002, maxLat - minLat);
    const spanLng = Math.max(0.002, maxLng - minLng);

    const padX = 85;
    const padY = 56;
    const w = 600;
    const h = 300;

    const project = ([lat, lng]) => {
      const x = padX + ((lng - minLng) / spanLng) * (w - padX * 2);
      const y = h - padY - ((lat - minLat) / spanLat) * (h - padY * 2);
      return [x.toFixed(1), y.toFixed(1)];
    };

    const projected = pts.map(project);
    const pathD = projected.map((p, i) => `${i === 0 ? "M" : "L"}${p[0]},${p[1]}`).join(" ");
    const [ox, oy] = projected[0];
    const [dx, dy] = projected[projected.length - 1];

    svgEl.innerHTML = `
      <rect width="600" height="300" fill="#f5f6f8" />
      <g stroke="#e4e7ee" stroke-width="1">
        <line x1="0" y1="75" x2="600" y2="75" />
        <line x1="0" y1="150" x2="600" y2="150" />
        <line x1="0" y1="225" x2="600" y2="225" />
        <line x1="150" y1="0" x2="150" y2="300" />
        <line x1="300" y1="0" x2="300" y2="300" />
        <line x1="450" y1="0" x2="450" y2="300" />
      </g>
      <path d="${pathD}" fill="none" stroke="#ff3d00" stroke-width="5.5" stroke-linecap="round" stroke-linejoin="round" ${
        app.selectedRouteMode === "walk" ? 'stroke-dasharray="9 7"' : ""
      } />
      <circle cx="${ox}" cy="${oy}" r="9" fill="#15171c" stroke="#ffffff" stroke-width="3" />
      <rect x="${Math.max(12, Math.min(440, Number(ox) - 60))}" y="${Math.max(10, Number(oy) - 36)}" width="120" height="23" rx="11.5" fill="#15171c" />
      <text x="${Math.max(72, Math.min(500, Number(ox)))}" y="${Math.max(25, Number(oy) - 21)}" text-anchor="middle" fill="#ffffff" font-size="11" font-weight="700">출발 · ${escapeHtml(routeData.origin.name.slice(0, 9))}</text>
      <circle cx="${dx}" cy="${dy}" r="10" fill="#ff3d00" stroke="#ffffff" stroke-width="3" />
      <rect x="${Math.max(12, Math.min(430, Number(dx) - 70))}" y="${Math.min(266, Number(dy) + 15)}" width="140" height="25" rx="12.5" fill="#ff3d00" />
      <text x="${Math.max(82, Math.min(500, Number(dx)))}" y="${Math.min(282, Number(dy) + 31)}" text-anchor="middle" fill="#ffffff" font-size="11.5" font-weight="700">도착 · ${escapeHtml(routeData.destination.name.slice(0, 10))}</text>
    `;
  }

  // ---- Central State Synchronization ----
  function renderState(state, opts = {}) {
    const prevStatus = app.state ? app.state.status : null;
    const prevRound = app.state ? app.state.round_num : null;
    app.state = state;

    if (prevRound !== null && prevRound !== state.round_num) {
      app.editingVote = false;
      app.voteFormHydratedRound = null;
      app.selectedPollIds = [];
      app.selectedCandIdx = 0;
      app.selectedRouteMode = null;
      app.routeOriginOverride = null;
      closeFortuneCookieOverlay();
      resetChoiceSlotsUI();
    }

    updateHeaderBadge(state);

    $("view-setup").classList.toggle("hidden", state.status !== "setup");
    $("view-voting").classList.toggle("hidden", state.status !== "voting");
    $("view-result").classList.toggle("hidden", state.status !== "result");

    if (state.status === "setup") {
      closeFortuneCookieOverlay();
      if (opts.fromReset || prevStatus !== "setup") {
        clearSetupDraft();
      } else {
        syncSetupUI();
      }
    } else if (state.status === "voting") {
      closeFortuneCookieOverlay();
      renderVotingView(state);
    } else if (state.status === "result") {
      renderResultView(state);
      const shouldReveal =
        prevStatus === "voting" &&
        state.mode !== "poll" &&
        app.lastRoundRevealed !== state.round_num &&
        state.result &&
        !state.result.all_closed &&
        state.result.winner &&
        state.result.winner.is_open;
      if (shouldReveal) {
        app.lastRoundRevealed = state.round_num;
        openFortuneCookieReveal(state.result);
      }
    }
  }

  async function refreshState(opts = {}) {
    try {
      const qs = new URLSearchParams({
        voter_id: app.voterId,
        host_token: getHostToken(),
      });
      const state = await apiGet(`/api/state?${qs.toString()}`);
      if (state.voter_id) syncVoterIdFromServer(state.voter_id);
      renderState(state, opts);
    } catch (e) {
      console.error(e);
    }
  }

  function disconnectSSE() {
    if (app.eventSource) {
      try { app.eventSource.close(); } catch {}
      app.eventSource = null;
    }
  }

  function connectSSE() {
    if (document.hidden) return;
    disconnectSSE();
    const es = new EventSource("/api/events");
    app.eventSource = es;
    es.onopen = () => {
      refreshState();
    };
    es.addEventListener("state", (ev) => {
      try {
        const data = JSON.parse(ev.data);
        refreshState({ fromReset: data.reason === "reset" });
      } catch {
        refreshState();
      }
    });
    es.onerror = () => {};
  }

  // ---- Event Bindings ----
  function bindEvents() {
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") {
        refreshState();
        connectSSE();
      } else {
        // Pause SSE in background tabs so Render free instance can sleep & save hours/RAM
        disconnectSSE();
      }
    });
    window.addEventListener("online", () => {
      if (!document.hidden) {
        refreshState();
        connectSSE();
      }
    });
    setInterval(() => {
      if (document.hidden) return;
      if (!app.eventSource || app.eventSource.readyState !== EventSource.OPEN) {
        refreshState();
      }
    }, 15000);

    // Fortune Cookie interaction bindings
    $("fc-cookie-scene").addEventListener("click", crackFortuneCookie);
    $("fc-cookie-scene").addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        crackFortuneCookie();
      }
    });
    $("btn-fc-confirm").addEventListener("click", closeFortuneCookieOverlay);
    $("fortune-overlay").addEventListener("click", (e) => {
      if (e.target.id === "fortune-overlay" && $("fc-cookie-scene").classList.contains("cracked")) {
        closeFortuneCookieOverlay();
      }
    });
    $("btn-replay-cookie").addEventListener("click", () => {
      if (app.state && app.state.result) {
        openFortuneCookieReveal(app.state.result);
      }
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !$("fortune-overlay").classList.contains("hidden")) {
        closeFortuneCookieOverlay();
      }
    });

    $("btn-share-url").addEventListener("click", async () => {
      const url = window.location.origin + "/";
      try {
        await navigator.clipboard.writeText(url);
        showToast("단아와 친구들 링크가 복사되었어요!");
      } catch {
        showToast(url);
      }
    });

    function disarmResetButton() {
      app.resetArmed = false;
      clearTimeout(app.resetConfirmTimer);
      const topBtn = $("btn-reset");
      if (topBtn) topBtn.textContent = "리셋";
    }

    async function triggerReset(skipGuard = false) {
      if (app.actionBusy) return;
      // Prevent accidental 1-tap wipe while friends have active votes in progress!
      if (
        !skipGuard &&
        app.state &&
        app.state.status === "voting" &&
        app.state.submission_count > 0 &&
        !app.resetArmed
      ) {
        app.resetArmed = true;
        $("btn-reset").textContent = "초기화 확인";
        showToast("투표가 진행 중이에요! 초기화하려면 리셋을 한 번 더 눌러주세요.");
        clearTimeout(app.resetConfirmTimer);
        app.resetConfirmTimer = setTimeout(disarmResetButton, 3500);
        return;
      }
      disarmResetButton();
      app.actionBusy = true;
      try {
        closeFortuneCookieOverlay();
        setHostToken("");
        app.routeOriginOverride = null;
        app.selectedCandIdx = 0;
        app.selectedRouteMode = null;
        app.editingVote = false;
        app.voteFormHydratedRound = null;
        app.selectedPollIds = [];
        const state = await apiPost("/api/reset");
        clearSetupDraft();
        resetChoiceSlotsUI();
        renderState(state, { fromReset: true });
        showToast("모든 위치·필터·투표가 초기화되었어요.");
      } catch (e) {
        showToast(e.message);
      } finally {
        app.actionBusy = false;
      }
    }
    $("btn-reset").addEventListener("click", () => triggerReset(false));
    $("btn-reset-bottom").addEventListener("click", () => triggerReset(true));

    // Mode Picker (Fortune Cookie vs Poll Mode)
    document.querySelectorAll("#setup-mode-picker .ct-mode-card").forEach((btn) => {
      btn.addEventListener("click", () => {
        app.draft.mode = btn.dataset.mode === "poll" ? "poll" : "fortune";
        if (app.draft.mode === "poll" && app.draft.pollOptions.length < 2) {
          app.draft.pollOptions = [{ restaurant: "", menu: "" }, { restaurant: "", menu: "" }];
        }
        renderPollSetupOptions();
        syncSetupUI();
      });
    });

    $("btn-add-poll-opt").addEventListener("click", () => {
      if (app.draft.pollOptions.length >= 5) return;
      app.draft.pollOptions.push({ restaurant: "", menu: "" });
      renderPollSetupOptions();
      const inputs = document.querySelectorAll("#poll-setup-list .poll-opt-rest");
      if (inputs.length) inputs[inputs.length - 1].focus();
    });

    // Attach nearby restaurant autocomplete to Fortune Cookie Mode inputs (PICK 1~3)
    document.querySelectorAll(".ct-rest-ac-input").forEach((inp) => {
      const drop = inp.parentElement && inp.parentElement.querySelector(".ct-ac-dropdown");
      attachRestaurantAutocomplete(inp, drop);
    });

    // Headcount controls
    $("btn-count-minus").addEventListener("click", () => {
      const cur = app.draft.expectedCount || 3;
      app.draft.expectedCount = Math.max(2, cur - 1);
      syncSetupUI();
    });
    $("btn-count-plus").addEventListener("click", () => {
      const cur = app.draft.expectedCount || 1;
      app.draft.expectedCount = Math.min(30, cur + 1);
      syncSetupUI();
    });
    document.querySelectorAll("#count-chips .ct-chip").forEach((btn) => {
      btn.addEventListener("click", () => {
        app.draft.expectedCount = Number(btn.dataset.count);
        syncSetupUI();
      });
    });

    // GPS & Location Search
    $("btn-gps-detect").addEventListener("click", () => {
      detectGpsLocation((loc) => {
        app.draft.origin = loc;
        $("location-search-input").value = loc.name;
        $("location-results").classList.add("hidden");
        syncSetupUI();
        showToast(`정밀 출발 위치: ${loc.name}`);
      });
    });

    $("btn-clear-location").addEventListener("click", () => {
      app.draft.origin = null;
      $("location-search-input").value = "";
      $("location-results").classList.add("hidden");
      $("location-search-input").focus();
      syncSetupUI();
    });

    document.querySelectorAll("#preset-location-chips .ct-chip").forEach((btn) => {
      btn.addEventListener("click", () => resolveLocationQuery(btn.dataset.loc));
    });

    const locInput = $("location-search-input");
    const locDrop = $("location-results");

    locInput.addEventListener("input", () => {
      clearTimeout(app.searchTimer);
      const q = locInput.value.trim();
      if (app.draft.origin && q !== app.draft.origin.name) {
        app.draft.origin = null;
        syncSetupUI();
      }
      if (!q) {
        locDrop.classList.add("hidden");
        return;
      }
      const seq = ++app.searchSeq;
      app.searchTimer = setTimeout(async () => {
        if (app.searchAbort) app.searchAbort.abort();
        app.searchAbort = new AbortController();
        try {
          const data = await apiGet(
            `/api/locations/search?q=${encodeURIComponent(q)}`,
            app.searchAbort.signal
          );
          if (seq !== app.searchSeq) return;
          const items = data.results || [];
          if (!items.length) {
            locDrop.innerHTML = `<div class="ct-search-item"><span class="ct-search-item-sub">일치하는 지역이 없어요. 역 이름이나 동네로 검색해 보세요.</span></div>`;
          } else {
            locDrop.innerHTML = items
              .map(
                (it, idx) => `
                <button type="button" class="ct-search-item" data-idx="${idx}">
                  <span class="ct-search-item-title">${escapeHtml(it.name)}</span>
                  <span class="ct-search-item-sub">${escapeHtml(it.address)}</span>
                </button>`
              )
              .join("");
            locDrop.querySelectorAll(".ct-search-item").forEach((el) => {
              el.addEventListener("click", () => {
                const chosen = items[Number(el.dataset.idx)];
                if (!chosen) return;
                app.draft.origin = { name: chosen.name, lat: chosen.lat, lng: chosen.lng };
                locInput.value = chosen.name;
                locDrop.classList.add("hidden");
                syncSetupUI();
              });
            });
          }
          locDrop.classList.remove("hidden");
        } catch (err) {
          if (err && err.name === "AbortError") return;
          locDrop.classList.add("hidden");
        }
      }, 160);
    });

    locInput.addEventListener("keydown", async (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        await resolveLocationQuery(locInput.value);
      }
    });

    locInput.addEventListener("blur", () => {
      setTimeout(() => {
        const q = locInput.value.trim();
        if (q && !app.draft.origin) {
          resolveLocationQuery(q, true);
        }
      }, 180);
    });

    document.addEventListener("click", (e) => {
      if (!e.target.closest(".ct-search-wrap")) {
        locDrop.classList.add("hidden");
      }
    });

    // Radius controls
    document.querySelectorAll("#radius-chips .ct-chip").forEach((btn) => {
      btn.addEventListener("click", () => {
        app.draft.maxRadiusKm = Number(btn.dataset.radius);
        syncSetupUI();
      });
    });
    $("radius-slider").addEventListener("input", (e) => {
      app.draft.maxRadiusKm = Number(e.target.value);
      syncSetupUI();
    });

    // Start Session ("시작~")
    $("btn-start-session").addEventListener("click", async () => {
      if (app.actionBusy) return;
      if (!app.draft.origin && locInput.value.trim()) {
        await resolveLocationQuery(locInput.value.trim(), true);
      }
      const { mode, expectedCount, origin, maxRadiusKm, pollOptions } = app.draft;
      if (!expectedCount || !origin || !maxRadiusKm) return;

      const payload = {
        mode,
        expected_count: expectedCount,
        origin_name: origin.name,
        origin_lat: origin.lat,
        origin_lng: origin.lng,
        max_radius_km: maxRadiusKm,
        max_choices: mode === "poll" ? 2 : 3,
      };
      if (mode === "poll") {
        payload.poll_options = pollOptions
          .filter((o) => (o.restaurant || "").trim().length > 0)
          .map((o) => ({ restaurant: o.restaurant.trim(), menu: (o.menu || "").trim() }));
        if (payload.poll_options.length < 2) {
          showToast("투표 모드에서는 후보 식당을 최소 2개 이상 입력해 주세요.");
          return;
        }
      }

      app.actionBusy = true;
      const btn = $("btn-start-session");
      btn.disabled = true;
      try {
        const res = await apiPost("/api/start", payload);
        if (res.host_token) setHostToken(res.host_token);
        app.selectedPollIds = [];
        renderState(res);
        showToast(
          mode === "poll"
            ? "투표 모드가 시작되었어요! 후보 중 최대 2개를 골라주세요."
            : "포츈쿠키 모드가 시작되었어요! 익명으로 픽을 입력해 주세요."
        );
      } catch (e) {
        showToast(e.message);
        syncSetupUI();
      } finally {
        app.actionBusy = false;
      }
    });

    // Poll Mode Submit Button (1~2 choices from host options)
    $("btn-submit-poll").addEventListener("click", async () => {
      if (app.actionBusy) return;
      if (!app.selectedPollIds.length) {
        showToast("가고 싶은 후보를 최소 1개(최대 2개) 선택해 주세요.");
        return;
      }
      app.actionBusy = true;
      $("btn-submit-poll").disabled = true;
      try {
        await apiPost("/api/vote", {
          voter_id: app.voterId,
          selected_option_ids: app.selectedPollIds.slice(0, 2),
        });
        app.editingVote = false;
        app.voteFormHydratedRound = null;
        showToast("익명 투표가 접수되었어요!");
        await refreshState();
      } catch (err) {
        showToast(err.message);
        if (app.state && app.state.status === "voting") renderVotingView(app.state);
      } finally {
        app.actionBusy = false;
      }
    });

    // Voting: Add/Remove slots 2 and 3
    $("btn-add-slot").addEventListener("click", () => {
      const b2 = $("choice-block-2");
      const b3 = $("choice-block-3");
      if (b2.classList.contains("hidden")) {
        b2.classList.remove("hidden");
        $("input-restaurant-2").focus();
      } else if (b3.classList.contains("hidden")) {
        b3.classList.remove("hidden");
        $("input-restaurant-3").focus();
      }
      syncChoiceSlotsUI();
    });

    $("btn-remove-slot2").addEventListener("click", () => {
      const b3 = $("choice-block-3");
      if (!b3.classList.contains("hidden")) {
        $("input-restaurant-2").value = $("input-restaurant-3").value;
        $("input-menu-2").value = $("input-menu-3").value;
        $("input-restaurant-3").value = "";
        $("input-menu-3").value = "";
        b3.classList.add("hidden");
      } else {
        $("input-restaurant-2").value = "";
        $("input-menu-2").value = "";
        $("choice-block-2").classList.add("hidden");
      }
      syncChoiceSlotsUI();
    });

    $("btn-remove-slot3").addEventListener("click", () => {
      $("input-restaurant-3").value = "";
      $("input-menu-3").value = "";
      $("choice-block-3").classList.add("hidden");
      syncChoiceSlotsUI();
    });

    $("vote-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      if (app.actionBusy) return;

      const slots = [
        { idx: 1, r: $("input-restaurant-1").value.trim(), m: $("input-menu-1").value.trim() },
        { idx: 2, r: $("input-restaurant-2").value.trim(), m: $("input-menu-2").value.trim() },
        { idx: 3, r: $("input-restaurant-3").value.trim(), m: $("input-menu-3").value.trim() },
      ];

      for (const s of slots) {
        if (!s.r && s.m) {
          showToast(`PICK 0${s.idx}의 식당 이름도 함께 입력해 주세요.`);
          $(`input-restaurant-${s.idx}`).focus();
          return;
        }
      }

      const choices = slots
        .filter((s) => s.r.length > 0)
        .map((s) => ({ restaurant: s.r, menu: s.m }));

      if (!choices.length) {
        showToast("가고 싶은 식당을 최소 1곳 입력해 주세요.");
        $("input-restaurant-1").focus();
        return;
      }

      app.actionBusy = true;
      $("btn-submit-vote").disabled = true;
      try {
        await apiPost("/api/vote", {
          voter_id: app.voterId,
          choices,
        });
        app.editingVote = false;
        app.voteFormHydratedRound = null;
        showToast("익명으로 픽이 접수되었어요!");
        await refreshState();
      } catch (err) {
        showToast(err.message);
      } finally {
        $("btn-submit-vote").disabled = false;
        app.actionBusy = false;
      }
    });

    $("btn-edit-my-vote").addEventListener("click", () => {
      app.editingVote = true;
      app.voteFormHydratedRound = null;
      renderVotingView(app.state);
    });

    $("btn-close-vote").addEventListener("click", async () => {
      if (app.actionBusy) return;
      app.actionBusy = true;
      $("btn-close-vote").disabled = true;
      try {
        app.selectedRouteMode = null;
        const res = await apiPost("/api/close", {
          voter_id: app.voterId,
          host_token: getHostToken(),
        });
        renderState(res);
      } catch (err) {
        showToast(err.message);
        if (app.state && app.state.status === "voting") renderVotingView(app.state);
      } finally {
        app.actionBusy = false;
      }
    });

    $("btn-next-rank").addEventListener("click", () => {
      const openCands = (app.state?.result?.candidates || []).filter((c) => c.is_open);
      if (openCands.length <= 1) return;
      app.selectedCandIdx = (app.selectedCandIdx + 1) % openCands.length;
      renderResultView(app.state);
      showToast(`${openCands[app.selectedCandIdx].rank}위 '${openCands[app.selectedCandIdx].name}' 정보로 전환했어요.`);
    });

    document.querySelectorAll("#route-mode-tabs .ct-mode-tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        app.selectedRouteMode = btn.dataset.mode;
        if (app.currentRouteData) {
          renderRouteModeVisual(app.currentRouteData, app.state?.result?.max_radius_km);
        }
      });
    });

    $("btn-relocate-route").addEventListener("click", () => {
      detectGpsLocation((loc) => {
        app.routeOriginOverride = loc;
        showToast(`출발지를 '${loc.name}' 기준으로 업데이트했어요.`);
        renderResultView(app.state);
      });
    });

    async function triggerRevote() {
      if (app.actionBusy) return;
      app.actionBusy = true;
      try {
        closeFortuneCookieOverlay();
        const res = await apiPost("/api/revote", {
          voter_id: app.voterId,
          host_token: getHostToken(),
        });
        renderState(res);
        showToast("같은 위치·반경으로 재투표를 시작했어요!");
      } catch (err) {
        showToast(err.message);
      } finally {
        app.actionBusy = false;
      }
    }
    $("btn-revote").addEventListener("click", triggerRevote);
    $("btn-revote-closed").addEventListener("click", triggerRevote);
  }

  bindEvents();
  clearSetupDraft();
  syncChoiceSlotsUI();
  refreshState();
  connectSSE();
})();
