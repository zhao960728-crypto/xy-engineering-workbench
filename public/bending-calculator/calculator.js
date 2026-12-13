(function () {
  "use strict";

  var core = window.BendingCalculatorCore;
  if (!core) return;

  var state = {
    segmentValues: [120, 80, 60],
    selectedScheme: 1,
    lastGeneralResult: null,
    lastGeneralCopy: "",
    lastCopperCopy: ""
  };

  function byId(id) { return document.getElementById(id); }
  function all(selector, parent) { return Array.prototype.slice.call((parent || document).querySelectorAll(selector)); }

  function escapeHtml(value) {
    return String(value).replace(/[&<>"]/g, function (char) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;" }[char];
    });
  }

  function showError(element, error) {
    element.textContent = error && error.message ? error.message : String(error || "计算失败");
    element.hidden = false;
  }

  function clearError(element) {
    element.textContent = "";
    element.hidden = true;
  }

  function readNumber(id) { return byId(id).value; }

  function setupTheme() {
    var stored = localStorage.getItem("theme");
    if (stored === "dark") document.body.classList.add("dark");
    byId("themeToggle").addEventListener("click", function () {
      document.body.classList.toggle("dark");
      localStorage.setItem("theme", document.body.classList.contains("dark") ? "dark" : "light");
    });
  }

  function selectTool(name, updateHash) {
    var isCopper = name === "copper";
    byId("generalTool").classList.toggle("hidden", isCopper);
    byId("copperTool").classList.toggle("hidden", !isCopper);
    byId("generalTab").classList.toggle("active", !isCopper);
    byId("copperTab").classList.toggle("active", isCopper);
    byId("generalTab").setAttribute("aria-selected", isCopper ? "false" : "true");
    byId("copperTab").setAttribute("aria-selected", isCopper ? "true" : "false");
    if (updateHash) history.replaceState(null, "", isCopper ? "#copper" : "#general");
  }

  function setupToolTabs() {
    all(".tool-tab").forEach(function (button) {
      button.addEventListener("click", function () { selectTool(button.dataset.tool, true); });
    });
    selectTool(location.hash === "#copper" ? "copper" : "general", false);
  }

  function renderSegments() {
    var list = byId("segmentList");
    list.innerHTML = state.segmentValues.map(function (value, index) {
      return '<div class="segment-row">' +
        '<label class="field"><span>第 ' + (index + 1) + ' 段</span><span class="number-wrap">' +
        '<input class="segment-input" type="number" min="0.01" step="0.01" value="' + escapeHtml(value) + '" aria-label="第 ' + (index + 1) + ' 段长度"><em>mm</em></span></label>' +
        '<button class="remove-segment" type="button" data-index="' + index + '" aria-label="删除第 ' + (index + 1) + ' 段">×</button></div>';
    }).join("");

    all(".remove-segment", list).forEach(function (button) {
      button.disabled = state.segmentValues.length === 1;
      button.addEventListener("click", function () {
        syncSegments();
        if (state.segmentValues.length > 1) state.segmentValues.splice(Number(button.dataset.index), 1);
        renderSegments();
      });
    });
  }

  function syncSegments() {
    state.segmentValues = all(".segment-input", byId("segmentList")).map(function (input) { return input.value; });
  }

  function resetGeneral() {
    state.segmentValues = [120, 80, 60];
    renderSegments();
    byId("generalThickness").value = "2";
    byId("generalBendCount").value = "2";
    byId("generalFactor90").value = "1.6";
    byId("generalDeductionSides").value = "2";
    byId("generalFactorAngle").value = "0.35";
    byId("generalPartAngle").value = "90";
    byId("generalRadius").value = "2";
    document.querySelector('input[name="calcMode"][value="90"]').checked = true;
    updateGeneralMode();
    calculateGeneral();
  }

  function updateGeneralMode() {
    var mode = document.querySelector('input[name="calcMode"]:checked').value;
    all(".mode-option").forEach(function (label) { label.classList.toggle("selected", label.querySelector("input").checked); });
    all(".mode-90").forEach(function (element) { element.classList.toggle("hidden", mode !== "90"); });
    all(".mode-angle").forEach(function (element) { element.classList.toggle("hidden", mode !== "angle"); });
  }

  function readGeneralInput() {
    syncSegments();
    var mode = document.querySelector('input[name="calcMode"]:checked').value;
    return {
      mode: mode,
      segments: state.segmentValues,
      thickness: readNumber("generalThickness"),
      bendCount: readNumber("generalBendCount"),
      factor: mode === "90" ? readNumber("generalFactor90") : readNumber("generalFactorAngle"),
      deductionSides: readNumber("generalDeductionSides"),
      partAngle: readNumber("generalPartAngle"),
      radius: readNumber("generalRadius")
    };
  }

  function buildAnnotation(result, input) {
    var lines = [];
    var name = byId("partName").value.trim();
    var width = byId("partWidth").value.trim();
    var quantity = byId("partQuantity").value.trim();
    var material = byId("partMaterial").value.trim();
    var coating = byId("partCoating").value.trim();
    if (name) lines.push("零件名：" + name);
    if (width) lines.push(width + "*" + core.formatNumber(Number(input.thickness)) + "*" + core.formatNumber(result.total));
    else lines.push(core.formatNumber(Number(input.thickness)) + "mm厚，展开 " + core.formatNumber(result.total) + "mm");
    if (quantity) lines.push(quantity + "件");
    if (material || coating) lines.push([material, coating].filter(Boolean).join(" "));
    return lines.join("\n");
  }

  function resultItemsHtml(items) {
    return items.map(function (item) {
      return '<div class="result-item"><span>' + escapeHtml(item.label) + '</span><strong>' +
        escapeHtml(core.formatNumber(item.value)) + (item.unit ? '<em>' + escapeHtml(item.unit) + '</em>' : "") +
        '</strong></div>';
    }).join("");
  }

  function renderGeneralResult(result, input) {
    var annotation = buildAnnotation(result, input);
    var copyLines = [
      "展开总长：" + core.formatNumber(result.total) + " mm",
      result.formula,
      "代入：" + result.substitution
    ];
    if (annotation) copyLines.push("", annotation);
    state.lastGeneralCopy = copyLines.join("\n");
    byId("generalResult").className = "result-card";
    byId("generalResult").innerHTML =
      '<div class="result-summary"><div><span>计算结果总长度</span><strong>' + escapeHtml(core.formatNumber(result.total)) + '<em>mm</em></strong></div>' +
      '<button class="copy-button" id="copyGeneral" type="button">复制结果</button></div>' +
      '<div class="result-body"><div class="formula-block"><code>' + escapeHtml(result.formula) + '</code><code>= ' + escapeHtml(result.substitution) + '</code></div>' +
      '<div class="result-items">' + resultItemsHtml(result.details) + '</div>' +
      '<pre class="annotation-output">' + escapeHtml(annotation) + '</pre></div>';
    byId("copyGeneral").addEventListener("click", function () { copyText(state.lastGeneralCopy, byId("copyGeneral")); });
  }

  function calculateGeneral() {
    var error = byId("generalError");
    clearError(error);
    try {
      var input = readGeneralInput();
      var result = core.generalCalculation(input);
      state.lastGeneralResult = result;
      renderGeneralResult(result, input);
      byId("differenceOutput").textContent = "输入目标长度后可计算每侧拉伸距";
      return result;
    } catch (calculationError) {
      showError(error, calculationError);
      return null;
    }
  }

  function setupGeneralTool() {
    renderSegments();
    byId("addSegment").addEventListener("click", function () {
      syncSegments();
      if (state.segmentValues.length >= 8) {
        showError(byId("generalError"), new Error("最多添加 8 段长度。"));
        return;
      }
      state.segmentValues.push("");
      renderSegments();
      all(".segment-input", byId("segmentList")).slice(-1)[0].focus();
    });
    all('input[name="calcMode"]').forEach(function (input) { input.addEventListener("change", updateGeneralMode); });
    byId("generalForm").addEventListener("submit", function (event) { event.preventDefault(); calculateGeneral(); });
    byId("resetGeneral").addEventListener("click", resetGeneral);
    byId("calculateDifference").addEventListener("click", function () {
      var output = byId("differenceOutput");
      if (!state.lastGeneralResult) { output.textContent = "请先完成上方展开计算"; return; }
      try {
        var value = core.calculateDifference(readNumber("customLength"), state.lastGeneralResult.total, readNumber("differenceDivisor"));
        output.innerHTML = "每侧拉伸距：<strong>" + escapeHtml(core.formatNumber(value)) + " mm</strong>";
      } catch (error) { output.textContent = error.message; }
    });
    calculateGeneral();
  }

  function renderSchemeList() {
    var schemes = core.COPPER_SCHEMES;
    byId("schemeList").innerHTML = Object.keys(schemes).map(function (key) {
      var scheme = schemes[key];
      return '<button class="scheme-button' + (scheme.id === state.selectedScheme ? " active" : "") + '" type="button" data-scheme="' + scheme.id + '">' +
        '<img src="' + escapeHtml(scheme.image) + '" alt="" width="144" height="112"><span><strong>方案 ' + scheme.id + '：' + escapeHtml(scheme.title) + '</strong><small>' + escapeHtml(scheme.description) + '</small></span></button>';
    }).join("");
    all(".scheme-button", byId("schemeList")).forEach(function (button) {
      button.addEventListener("click", function () { selectScheme(Number(button.dataset.scheme), true); });
    });
  }

  function selectScheme(schemeId, loadSample) {
    state.selectedScheme = schemeId;
    var scheme = core.COPPER_SCHEMES[schemeId];
    renderSchemeList();
    byId("schemeNumber").textContent = "方案 " + scheme.id;
    byId("schemeTitle").textContent = scheme.title;
    byId("schemeDescription").textContent = scheme.description;
    byId("schemeImage").src = scheme.image;
    byId("schemeImage").alt = scheme.title + "尺寸示意图";
    byId("copperFields").innerHTML = scheme.fields.map(function (field) {
      var sample = loadSample ? scheme.sample[field[0]] : "";
      return '<label class="field"><span>' + escapeHtml(field[1]) + '</span><span class="number-wrap"><input class="copper-field" data-key="' + escapeHtml(field[0]) + '" type="number" min="0.01" step="0.01" value="' + escapeHtml(sample) + '"><em>mm</em></span></label>';
    }).join("");
    clearError(byId("copperError"));
    updateRadiusHint();
    byId("copperResult").className = "copper-result result-card empty";
    byId("copperResult").innerHTML = '<div class="empty-graphic" aria-hidden="true"><span></span><span></span><span></span></div><h2>等待计算</h2><p>输入尺寸后，显示展开总长与折弯线位置。</p>';
    var thicknessField = document.querySelector('.copper-field[data-key="T"]');
    if (thicknessField) thicknessField.addEventListener("input", updateRadiusHint);
  }

  function loadCopperSample() {
    var scheme = core.COPPER_SCHEMES[state.selectedScheme];
    all(".copper-field", byId("copperFields")).forEach(function (input) { input.value = scheme.sample[input.dataset.key]; });
    byId("copperK").value = "0.5";
    byId("copperRadius").value = "";
    updateRadiusHint();
    calculateCopper();
  }

  function updateRadiusHint() {
    var thicknessField = document.querySelector('.copper-field[data-key="T"]');
    var hint = byId("radiusHint");
    if (!thicknessField || !thicknessField.value) { hint.textContent = "留空时按厚度自动推荐"; return; }
    try {
      hint.textContent = "当前厚度推荐内 R：" + core.formatNumber(core.recommendedInnerRadius(thicknessField.value)) + " mm";
    } catch (error) {
      hint.textContent = "该厚度需填写实际内 R";
    }
  }

  function readCopperValues() {
    var values = {};
    all(".copper-field", byId("copperFields")).forEach(function (input) { values[input.dataset.key] = input.value; });
    return values;
  }

  function renderCopperResult(result) {
    state.lastCopperCopy = [
      result.scheme.title,
      "铜排展开总长：" + core.formatNumber(result.total) + " mm"
    ].concat(result.items.map(function (item) { return item.label + "：" + core.formatNumber(item.value) + (item.unit ? " " + item.unit : ""); })).join("\n");
    byId("copperResult").className = "copper-result result-card";
    byId("copperResult").innerHTML =
      '<div class="result-summary"><div><span>铜排展开总长</span><strong>' + escapeHtml(core.formatNumber(result.total)) + '<em>mm</em></strong></div>' +
      '<button class="copy-button" id="copyCopper" type="button">复制结果</button></div>' +
      '<div class="result-body"><div class="result-items">' + resultItemsHtml(result.items.filter(function (item) { return item.label !== "铜排展开总长"; })) + '</div>' +
      '<div class="result-reference"><h3>折弯线位置参考</h3><img src="' + escapeHtml(result.scheme.resultImage) + '" alt="' + escapeHtml(result.scheme.title) + '折弯线位置参考图" width="880" height="420"></div>' +
      '<ul class="result-notes">' + result.notes.map(function (note) { return '<li>' + escapeHtml(note) + '</li>'; }).join("") + '</ul></div>';
    byId("copyCopper").addEventListener("click", function () { copyText(state.lastCopperCopy, byId("copyCopper")); });
  }

  function calculateCopper() {
    var error = byId("copperError");
    clearError(error);
    try {
      var radiusValue = byId("copperRadius").value.trim();
      var result = core.calculateCopper(state.selectedScheme, readCopperValues(), {
        kFactor: readNumber("copperK"),
        innerRadius: radiusValue === "" ? undefined : radiusValue
      });
      renderCopperResult(result);
      return result;
    } catch (calculationError) {
      showError(error, calculationError);
      return null;
    }
  }

  function setupCopperTool() {
    selectScheme(1, true);
    byId("loadCopperSample").addEventListener("click", loadCopperSample);
    byId("copperForm").addEventListener("submit", function (event) { event.preventDefault(); calculateCopper(); });
    byId("copperRadius").addEventListener("input", updateRadiusHint);
  }

  function copyText(text, button) {
    function done() {
      var old = button.textContent;
      button.textContent = "已复制";
      window.setTimeout(function () { button.textContent = old; }, 1200);
    }
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(done).catch(function () { fallbackCopy(text, done); });
    } else fallbackCopy(text, done);
  }

  function fallbackCopy(text, done) {
    var textarea = document.createElement("textarea");
    textarea.value = text;
    textarea.setAttribute("readonly", "");
    textarea.style.position = "fixed";
    textarea.style.opacity = "0";
    document.body.appendChild(textarea);
    textarea.select();
    try { document.execCommand("copy"); done(); } finally { textarea.remove(); }
  }

  setupTheme();
  setupToolTabs();
  setupGeneralTool();
  setupCopperTool();
})();
