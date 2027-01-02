// 靜態演示引擎：把後端 redflag.py / assessment.py / rag.py+quality.py / quiz.py 的規則
// 移植到瀏覽器內執行。無後端、無 LLM、無網路請求；資料只在頁面記憶體。
// 「生成」一步用規則從檢索章節組裝（對應後端 llm_client.MockClient）。
(function (root) {
  'use strict';

  // ── 紅旗（redflag.py v2）─────────────────────────────────────
  // 規則（詞庫、否定詞、假設語境、體溫樣式）一律來自 data.redflag —— 由 scripts/build_pages.py
  // 從 backend/redflag.py 匯出，演示引擎不另外手抄，避免兩邊分歧。邏輯對應 redflag._keyword_screen；
  // 一致性由 scripts/test_pages_engine.js 以 backend/redflag_cases.json 驗證。
  var _rfCache = null;
  function rf(data) {
    if (_rfCache && _rfCache.src === data.redflag) return _rfCache;
    var R = data.redflag;
    _rfCache = {
      src: R,
      split: new RegExp(R.clauseSplit, 'g'),
      temp: new RegExp(R.tempRe, 'g'), tempCtx: new RegExp(R.tempCtxRe, 'g'), zh: new RegExp(R.zhTempRe, 'g')
    };
    return _rfCache;
  }
  function normalizeText(t) { return String(t || '').normalize('NFKC').replace(/([袂毋嗎])\s+/g, '$1,').replace(/\s+/g, '').toLowerCase(); }
  function splitClauses(t, data) { return t.split(rf(data).split).filter(function (c) { return c; }); }
  function findAll(clause, pat) {
    var out = [];
    if (pat.indexOf('re:') === 0) {
      var re = new RegExp(pat.slice(3), 'g'), m;
      while ((m = re.exec(clause)) !== null) { out.push({ pos: m.index, label: m[0] }); if (m[0] === '') re.lastIndex++; }
      return out;
    }
    var i = clause.indexOf(pat);
    while (i !== -1) { out.push({ pos: i, label: pat }); i = clause.indexOf(pat, i + 1); }
    return out;
  }
  function endsWith(s, x) { return s.length >= x.length && s.slice(s.length - x.length) === x; }
  function immediatelyNegated(prefix, R) {
    if (endsWith(prefix, '袂') || endsWith(prefix, '毋')) return true;   // 台語的「不」要直接接著關鍵字才算
    var p = prefix, changed = true;
    while (changed && p) {
      changed = false;
      for (var i = 0; i < R.fillers.length; i++) {
        if (endsWith(p, R.fillers[i])) { p = p.slice(0, p.length - R.fillers[i].length); changed = true; }
      }
    }
    return R.negCues.some(function (n) { return endsWith(p, n); });
  }
  function hypothetical(prefix, R) {
    var p = prefix.replace(new RegExp(R.notHypothetical, 'g'), '');
    return R.hypothetical.some(function (h) { return p.indexOf(h) !== -1; });
  }
  // 台語換成華語再比對一次：對應 redflag.from_taigi
  function fromTaigi(norm, R) {
    if (!new RegExp(R.taigiSign).test(norm)) return null;
    var out = R.taigi.reduce(function (t, r) { return t.replace(new RegExp(r[0], 'g'), r[1].replace(/\\(\d)/g, '$$$1')); }, norm);
    return out !== norm ? out : null;
  }
  function suppressed(clause, pos, R) {
    var prefix = clause.slice(0, pos);
    if (hypothetical(prefix, R)) return true;
    return immediatelyNegated(prefix, R);
  }
  function matchRules(clauses, rules, R) {
    var hits = [];
    rules.forEach(function (rule) {
      var cat = rule[0], pat = rule[1];
      if (pat.indexOf('text:') === 0) return;
      for (var c = 0; c < clauses.length; c++) {
        var cl = clauses[c];
        var hit = findAll(cl, pat).filter(function (h) { return !suppressed(cl, h.pos, R); })[0];
        if (hit) { hits.push([cat, hit.label]); break; }
      }
    });
    return hits;
  }
  // 跨逗號的整句規則與腹瀉次數：對應 redflag._match_text_rules、_stool_screen
  function matchTextRules(sents, rules, R) {
    var hits = [];
    rules.forEach(function (rule) {
      if (rule[1].indexOf('text:') !== 0) return;
      sents.forEach(function (s) {
        findAll(s, 're:' + rule[1].slice(5)).forEach(function (h) {
          var start = s.lastIndexOf(',', h.pos - 1) + 1;
          if (h.pos === 0) start = 0;
          if (!suppressed(s.slice(start), h.pos - start, R)) hits.push([rule[0], h.label]);
        });
      });
    });
    return hits;
  }
  function stoolExcluded(prefix, gap, R) {
    var K = R.stool, near = prefix + gap, t = function (k, x) { return new RegExp(K[k]).test(x); };
    return hypothetical(near, R) || immediatelyNegated(prefix, R) ||
      t('under', gap) || t('other', gap) || (t('span', near) && !t('daily', near)) || (t('past', near) && !t('now', near));
  }
  function stoolScreen(sents, R) {
    var K = R.stool, prefixOf = function (s, pos) { return s.slice(pos ? s.lastIndexOf(',', pos - 1) + 1 : 0, pos); };
    for (var i = 0; i < sents.length; i++) {
      var s = sents[i], watery = new RegExp(K.watery).test(s);
      var b = findAll(s, 're:' + K.before).filter(function (h) {
        var prefix = prefixOf(s, h.pos);
        var nth = h.label[0] === '第' && (new RegExp(K.course).test(prefix) || !new RegExp(K.now + '|已經|了').test(s));
        return watery && !nth && !stoolExcluded(prefix, '', R);
      })[0];
      if (b) return new RegExp(K.count).exec(b.label)[0];
      var subs = findAll(s, 're:' + K.subject), counts = findAll(s, 're:' + K.count);
      for (var j = 0; j < subs.length; j++) {
        var h = subs[j], end = h.pos + h.label.length;
        if ((/廁所|尿布/.test(h.label) && !watery) || (h.label === '拉' && new RegExp(K.exercise).test(s))) continue;
        for (var k = 0; k < counts.length; k++) {
          var c = counts[k], gap = s.slice(end, c.pos);
          if (c.pos < end || gap.length > K.gap) continue;
          if (!stoolExcluded(prefixOf(s, h.pos), gap, R)) return h.label + (gap.length < 7 ? gap : '…') + c.label;
        }
      }
    }
    return null;
  }
  function parseTemperature(clause, data) {
    var R = data.redflag, X = rf(data), vals = [], m;
    var inClause = function (w) { return clause.indexOf(w) !== -1; };
    if (R.ambient.some(inClause) && !R.body.some(inClause)) return null;
    [X.temp, X.tempCtx].forEach(function (re) {
      re.lastIndex = 0;
      while ((m = re.exec(clause)) !== null) vals.push(parseFloat(m[1]));
    });
    if (/度|燒|溫/.test(clause)) {
      X.zh.lastIndex = 0;
      while ((m = X.zh.exec(clause)) !== null) vals.push(R.zhNum[m[1]] + (m[2] ? 0.5 : 0));
    }
    if (!R.notTemp.some(inClause)) findAll(clause, 're:' + R.bareTempRe).forEach(function (h) { vals.push(parseFloat(h.label)); });
    vals = vals.filter(function (v) { return v >= 35 && v <= 43; });
    return vals.length ? Math.max.apply(null, vals) : null;
  }
  function fmtTemp(t) { return String(Math.round(t * 10) / 10); }
  function temperatureScreen(clauses, data) {
    var R = data.redflag, best = null;
    clauses.forEach(function (cl) {
      var t = parseTemperature(cl, data);
      if (t === null) return;
      var m = /\d|三十|四十|三[七八九]/.exec(cl);
      if (m && immediatelyNegated(cl.slice(0, m.index), R)) return;
      var at = m ? m.index : cl.length, rest = cl.slice(at);
      if (hypothetical(cl.slice(0, at), R) || R.hypothetical.some(function (h) { return ['預防', '避免', '以免'].indexOf(h) === -1 && rest.indexOf(h) !== -1; })) return;
      if (best === null || t > best) best = t;
    });
    if (best === null) return null;
    // 門檻依科別設定（data.redflag.tempHigh／tempMedium；null 代表不判）
    if (R.tempHigh != null && best >= R.tempHigh) return ['high', '體溫' + fmtTemp(best) + '°C'];
    if (R.tempMedium != null && best >= R.tempMedium) return ['medium', '體溫' + fmtTemp(best) + '°C'];
    return null;
  }
  function uniq(a) { return a.filter(function (x, i) { return a.indexOf(x) === i; }); }

  function screenRedFlag(text, data) {
    var order = { none: 0, medium: 1, high: 2 }, norm = normalizeText(text);
    var found = screenNorm(norm, data), other = found.severity === 'high' ? null : fromTaigi(norm, data.redflag);
    if (!other) return found;
    other = screenNorm(other, data);
    return order[other.severity] > order[found.severity] ? other : found;
  }
  function screenNorm(norm, data) {
    var R = data.redflag, cl = splitClauses(norm, data);
    var self = uniq(R.selfHarm.map(function (k) {
      if (k.indexOf('re:') !== 0) return norm.indexOf(k) !== -1 ? k : null;
      var m = new RegExp(k.slice(3)).exec(norm); return m ? m[0] : null;
    }).filter(Boolean));
    if (self.length) return { severity: 'high', keywords: self, kind: 'self_harm', category: 'self_harm' };
    var temp = temperatureScreen(cl, data);
    var sents = norm.split(new RegExp(R.sentenceSplit)).filter(Boolean);
    var high = matchRules(cl, R.high, R).concat(matchTextRules(sents, R.high, R));
    var stool = stoolScreen(sents, R);
    if (stool) high.push(['dehydration', stool]);
    if (temp && temp[0] === 'high') high.unshift(['fever', temp[1]]);
    if (high.length) return { severity: 'high', keywords: uniq(high.map(function (h) { return h[1]; })), kind: 'physical', category: high[0][0] };
    var med = matchRules(cl, R.medium, R).concat(matchTextRules(sents, R.medium, R));
    if (temp && temp[0] === 'medium') med.unshift(['fever', temp[1]]);
    if (med.length) return { severity: 'medium', keywords: uniq(med.map(function (h) { return h[1]; })), kind: 'medium', category: med[0][0] };
    return { severity: 'none', keywords: [], kind: 'none', category: 'none' };
  }

  // ── 症狀評估（assessment.py）─────────────────────────────────
  var ESAS_SEVERE = 7;
  // 症狀評估協定來自 data.protocols（scripts/build_pages.py 從預設科別的 knowledge/<科別>/manifest.json 匯出），
  // 不在引擎裡另外手抄。
  function protocolsOf(data) { return (data && data.protocols) || []; }
  function protocolByKey(data, key) {
    var list = protocolsOf(data);
    for (var i = 0; i < list.length; i++) if (list[i].key === key) return list[i];
    return null;
  }
  var ABORT = ['先不用', '不用了', '算了', '沒事了', '不想說', '跳過', '不用問'];
  var CN = { '零': 0, '一': 1, '兩': 2, '二': 2, '三': 3, '四': 4, '五': 5, '六': 6, '七': 7, '八': 8, '九': 9 };

  // 資訊型提問（預防、假設、原因）且沒有描述當下狀況 → 不進評估。線索來自 data.assessmentCues（assessment.py 匯出）
  function isInfoQuestion(text, data) {
    var C = data && data.assessmentCues;
    if (!C) return false;
    var has = function (list) { return list.some(function (k) { return text.indexOf(k) !== -1; }); };
    return has(C.info) && !has(C.present);
  }
  function detectSymptom(text, data) {
    if (isInfoQuestion(text, data)) return null;
    var list = protocolsOf(data);
    for (var i = 0; i < list.length; i++) {
      if (list[i].keywords.some(function (k) { return text.indexOf(k) !== -1; })) return list[i];
    }
    return null;
  }
  function cnToInt(s) {
    s = s.trim();
    if (!s) return null;
    if (s.indexOf('十') !== -1) {
      var parts = s.split('十'), left = parts[0], right = parts[1] || '';
      var tens = left ? (CN[left] !== undefined ? CN[left] : 1) : 1;
      var ones = right ? (CN[right] || 0) : 0;
      return tens * 10 + ones;
    }
    if (s.length === 1 && CN[s] !== undefined) return CN[s];
    return null;
  }
  // 與 assessment.py 的 _extract_number 相同：「我一直拉」的「一」不可當成 1 分
  function extractNumber(text) {
    var m = text.match(/(?:^|\D)(\d+)(?!\d|\s*[次回趟遍天日週周月年度℃點小時個包杯顆公]|\s*分鐘)/);
    if (m) return parseInt(m[1], 10);
    var rest = text.replace(/[\s，。、！？!?.~～]|大概|大約|差不多|應該|可能|我|覺得|給|約|是|有|吧|啊|喔|左右/g, '');
    return /^[零一二兩三四五六七八九十]+$/.test(rest) ? cnToInt(rest) : null;
  }
  function extractCount(text, units) {
    var m = text.match(new RegExp('(\\d+)\\s*[' + units + ']'));
    if (m) return parseInt(m[1], 10);
    m = text.match(new RegExp('([零一二兩三四五六七八九十]+)\\s*[' + units + ']'));
    if (m) return cnToInt(m[1]);
    return extractNumber(text);
  }
  function has(text, words) { return words.some(function (w) { return text.indexOf(w) !== -1; }); }
  function severityNumber(text) {
    var n = extractNumber(text);
    if (n === null) {
      var m = text.match(/([零一二兩三四五六七八九十]+)\s*分(?!鐘)/);
      if (m) n = cnToInt(m[1]);
    }
    return n === null ? null : Math.max(0, Math.min(10, n));
  }
  // 程度詞對照來自 data.assessmentCues.degree（assessment.DEGREE 匯出）：逐句由上往下先中先贏，取最嚴重的一句
  function severityWords(text, data) {
    var C = data.assessmentCues, max = null;
    text.split(new RegExp(C.clause)).forEach(function (c) {
      var hit = c && C.degree.find(function (d) { return new RegExp(d[1]).test(c); });
      if (hit && hit[0] !== null && (max === null || hit[0] > max)) max = hit[0];
    });
    return max;
  }
  function parseSeverity(text, data) {
    var n = severityNumber(text);
    return n === null ? severityWords(text, data) : n;
  }

  // ── 檢索（rag.py 的靜態替代）─────────────────────────────────
  var STOP = '的了嗎我你您要什麼怎麼可以請問是有在會不會呢啊吧喔哦嘛也還都很就跟和與或之後之前一直現在今天';
  function bigrams(s) {
    s = s.replace(/[\s，。、；：！？（）()「」『』【】\[\]…—\-\.,!?:;"'0-9０-９]/g, '');
    s = s.split('').filter(function (c) { return STOP.indexOf(c) === -1; }).join('');
    var set = {};
    for (var i = 0; i + 1 < s.length; i++) set[s.slice(i, i + 2)] = true;
    return set;
  }
  function retrieve(query, data, opts) {
    opts = opts || {};
    var qb = bigrams(query), qn = Object.keys(qb).length || 1;
    var out = [];
    data.leaflets.forEach(function (lf) {
      if (opts.code && lf.code !== opts.code) return;
      var kwHits = lf.keywords.filter(function (k) { return query.indexOf(k) !== -1; }).length;
      var kwScore = Math.min(kwHits, 3) / 3;
      lf.sections.forEach(function (sec) {
        var sb = bigrams(sec.title + sec.text), hit = 0;
        for (var g in qb) if (sb[g]) hit++;
        var overlap = hit / qn;
        var score = opts.code ? 0.5 + 0.5 * overlap : 0.6 * kwScore + 0.4 * overlap;
        out.push({ code: lf.code, topic: lf.topic, section: sec.title, text: sec.text,
          score: Math.round(score * 1000) / 1000, kwHits: kwHits, overlap: Math.round(overlap * 100) / 100 });
      });
    });
    out.sort(function (a, b) { return b.score - a.score; });
    return out.slice(0, opts.topK || 5);
  }
  var MIN_SCORE = 0.2;   // 低於此視為「無可用來源」→ 品質閘轉介

  // 病患端固定文字一律來自 data.safetyText（由 backend/safety_text.py 匯出）

  // ── 生成（對應 MockClient）───────────────────────────────────
  function sentences(text, stopDrug) {
    return text.split(/[。；\n]+/).map(function (s) {
      return s.replace(/^[\s\-•*　]+/, '').replace(/^[（(][一二三四五六七八九十\d]+[）)]/, '').trim();
    }).filter(function (s) { return s.length >= 8 && !/[：:]$/.test(s) && s.indexOf(stopDrug) === -1; });
  }
  function compose(docs, tone, stopDrug) {
    var cfg = { simple: [1, 2], general: [2, 3], detailed: [2, 4] }[tone] || [2, 3];
    var byLeaflet = {}, order = [];
    docs.filter(function (d) { return d.score >= MIN_SCORE; }).forEach(function (d) {
      var key = d.code + ' ' + d.topic;
      if (!byLeaflet[key]) { byLeaflet[key] = []; order.push(key); }
      sentences(d.text, stopDrug).forEach(function (s) { if (byLeaflet[key].indexOf(s) === -1) byLeaflet[key].push(s); });
    });
    if (!order.length) return null;
    var lines = [];
    order.slice(0, cfg[0]).forEach(function (key) {
      lines.push('根據衛教資料《' + key + '》：');
      byLeaflet[key].slice(0, cfg[1]).forEach(function (p) { lines.push('• ' + p + '。'); });
      lines.push('');
    });
    lines.push(tone === 'simple' ? '慢慢來，有不舒服隨時跟護理師說。' : '以上內容僅供衛教參考，若症狀持續或加重，請告知您的醫療團隊。');
    return lines.join('\n');
  }

  // ── 對話流程（main.py /chat）─────────────────────────────────
  function highReply(data, category) {
    var t = data.safetyText.emergency;
    return t[category] || t.other;
  }

  function createSession(patient) {
    return { patient: patient, messages: [], assessment: null, scores: [], alerts: [], quiz: [], events: [] };
  }
  function now() { return new Date().toISOString(); }
  function log(s, type, payload) { s.events.push({ ts: now(), type: type, payload: payload || {} }); }

  function chat(session, text, data) {
    var s = session, trace = [], resp;
    s.messages.push({ role: 'patient', text: text, ts: now() });

    // ① 紅旗
    var flag = screenRedFlag(text, data);
    trace.push({ step: '① 紅旗篩檢', result: flag.severity === 'none' ? '未命中' :
      (flag.severity.toUpperCase() + '（' + flag.keywords.join('、') + (flag.kind === 'self_harm' ? '；自傷類不套否定規則' : '') + '）') });
    // 評估正在問次數，病患回「拉了8次」：交給評估判為緊急（同 chat_service）
    var asked = s.assessment && s.assessment.step === 'ask_field' ? protocolByKey(data, s.assessment.symptom) : null;
    var counted = asked && asked.field === 'count' && asked.highCount != null && (extractCount(text, '次回趟遍') || 0) >= asked.highCount &&
      asked.key === 'diarrhea' && asked.escalates && asked.escalateCount != null && !has(text, ABORT) &&
      flag.keywords.every(function (k) { return /[次回趟遍]$/.test(k); });
    if (flag.severity === 'high' && !counted) {
      s.alerts.push({ ts: now(), level: 'high', trigger: flag.keywords.join('；'), type: 'EMERGENCY_ALERT', message: text });
      log(s, 'redflag_high', { terms: flag.keywords });
      if (s.assessment) { s.assessment = null; log(s, 'assessment_abort', { by: 'redflag' }); }
      trace.push({ step: '短路', result: '立刻通知研究人員 + 固定安全回覆，不進 RAG／LLM' });
      resp = { reply: highReply(data, flag.category), sources: [], emergency: true, level: 'high', keywords: flag.keywords, quality: 'redflag_shortcut', trace: trace };
      s.messages.push({ role: 'bot', text: resp.reply, ts: now(), resp: resp });
      return resp;
    }
    var mediumAlert = function () {
      if (flag.severity === 'medium') s.alerts.push({ ts: now(), level: 'medium', trigger: flag.keywords.join('；'), type: 'MEDIUM_FLAG', message: text });   // v2：MEDIUM 也推播、進未確認清單
    };

    // ② 症狀評估（流程同 assessment.advance：只說「很痛」先確認一次；聽不懂只重問一次，再聽不懂就照一般提問回答）
    var skip = null;
    // 已經知道 7 分以上（在問次數，或只差確認「很痛」）就不可以這樣算了（assessment.severe_score）
    var known = s.assessment && { ask_field: s.assessment.data.score, confirm_severe: s.assessment.data.said }[s.assessment.step];
    var severe = known != null && known >= ESAS_SEVERE;
    if (s.assessment && !severe && Date.now() - s.assessment.at > 2 * 3600 * 1000) { s.assessment = null; log(s, 'assessment_abort', { by: 'expired' }); }
    if (s.assessment) s.assessment.at = Date.now();
    if (s.assessment) {
      var st = s.assessment, proto = protocolByKey(data, st.symptom);
      if (has(text, ABORT)) {
        if (severe && !(st.step === 'confirm_severe' && has(text, ['沒事']))) {
          trace.push({ step: '② 症狀評估', result: '病患不想再回答，但已經說了 7 分以上 → 照樣通知' });
          st.data.score = known;
          return complete(s, proto, st.data, trace, flag, data, mediumAlert);
        }
        s.assessment = null; log(s, 'assessment_abort', { symptom: proto.key });
        trace.push({ step: '② 症狀評估', result: '病患中止，清除狀態' });
        return finish(s, '好的，那我們先不談這個。您有其他想了解的嗎？', [], 'assessment', trace, flag, mediumAlert);
      }
      var step = st.step, sc = null;
      if (step !== 'ask_field') {
        sc = severityNumber(text);
        var words = sc === null, bareNo = /^\s*(不是|不對|不會|沒有|不|沒)(的|啦|喔|啊|吧)*[，。！!\s]*$/.test(text);
        if (words) sc = severityWords(text, data);
        if (step === 'confirm_severe' && words && (bareNo || sc === null || sc >= ESAS_SEVERE)) {
          if (bareNo || /^\s*(不是|不對)/.test(text)) {
            st.step = 'ask_severity';
            trace.push({ step: '② 症狀評估', result: '病患說不是 7 分以上 → 請他直接給分數' });
            return finish(s, '好的，那您會給幾分呢？（0＝完全不會，10＝最嚴重）', [], 'assessment', trace, flag, mediumAlert);
          }
          sc = st.data.said;
        } else if (words && sc !== null && sc >= ESAS_SEVERE && st.data.said === undefined) {
          st.data.said = sc; st.step = 'confirm_severe';
          trace.push({ step: '② 症狀評估', result: '只有「很、受不了」這類說法 → 先確認是不是 7 分以上' });
          return finish(s, '您的意思是 7 分以上、比較嚴重嗎？', [], 'assessment', trace, flag, mediumAlert);
        }
        if (sc === null && st.data.retried) {
          s.assessment = null; skip = proto.key; log(s, 'assessment_abort', { symptom: proto.key, by: 'unclear' });
          trace.push({ step: '② 症狀評估', result: '重問後仍沒有分數 → 結束評估，照一般提問回答' });
          step = '';
        } else if (sc === null) {
          st.step = 'ask_severity'; st.data.retried = true; st.data.question = st.data.question + '。' + text;
          trace.push({ step: '② 症狀評估', result: '解析不出 0–10 分 → 重問一次' });
          return finish(s, '方便用 0 到 10 的數字告訴我嗎？（0＝完全不會，10＝最嚴重）', [], 'assessment', trace, flag, mediumAlert);
        }
      }
      if (sc !== null) {
        st.data.score = sc;
        if (proto.field) {
          st.step = 'ask_field';
          trace.push({ step: '② 症狀評估', result: proto.name + ' 嚴重度 ' + sc + '/10 → 續問' + (proto.field === 'count' ? '次數' : '天數') });
          return finish(s, proto.question, [], 'assessment', trace, flag, mediumAlert);
        }
        return complete(s, proto, st.data, trace, flag, data, mediumAlert);
      }
      if (step === 'ask_field') {
        var cnt = extractCount(text, proto.field === 'count' ? '次回趟遍' : '天日');
        if (cnt !== null) st.data[proto.field] = cnt; else st.data.question += '。' + text;
        return complete(s, proto, st.data, trace, flag, data, mediumAlert);
      }
    }
    if (!s.assessment) {
      var p = detectSymptom(text, data);
      if (p && p.key !== skip) {
        s.assessment = { symptom: p.key, step: 'ask_severity', data: { question: text }, at: Date.now() };
        log(s, 'assessment_start', { symptom: p.key });
        trace.push({ step: '② 症狀評估', result: '偵測到「' + p.name + '」→ 開始 ESAS-r 0–10 追問（不進 RAG／LLM）' });
        return finish(s, '聽起來您有「' + p.name + '」的不舒服，我先簡單了解一下狀況。如果 0 分是完全不會、10 分是最嚴重，您會給幾分呢？', [], 'assessment', trace, flag, mediumAlert);
      }
      if (!skip) trace.push({ step: '② 症狀評估', result: '未偵測到症狀關鍵字' });
    }

    // ③ RAG
    return ragAnswer(s, text, null, '', trace, flag, data, mediumAlert);
  }

  function complete(s, proto, d, trace, flag, data, mediumAlert) {
    var score = d.score, extra = {};
    if (proto.field && d[proto.field] !== undefined) extra[proto.field] = d[proto.field];
    s.scores.push({ ts: now(), symptom: proto.key, name: proto.name, score: score, extra: extra });
    s.assessment = null;
    var overScore = score !== null && score >= ESAS_SEVERE;
    var overCount = proto.escalateCount != null && extra[proto.field] != null && extra[proto.field] >= proto.escalateCount;
    var escalate = proto.escalates && (overScore || overCount);
    var overHigh = proto.highCount != null && extra[proto.field] != null && extra[proto.field] >= proto.highCount;
    var level = escalate && overHigh ? 'high' : 'medium';
    log(s, 'assessment_complete', { symptom: proto.key, score: score, extra: extra, escalate: escalate });
    var fieldTxt = extra[proto.field] != null ? ('，' + (proto.field === 'count' ? '次數約 ' : '天數約 ') + extra[proto.field] + (proto.field === 'count' ? ' 次' : ' 天')) : '';
    if (escalate) {
      s.alerts.push({ ts: now(), level: level, trigger: proto.key + ':' + score, type: 'SYMPTOM_ALERT', message: proto.name + ' 嚴重度 ' + score + '/10' + fieldTxt });
      trace.push({ step: '② 症狀評估', result: '達門檻（≥' + ESAS_SEVERE + ' 分' + (proto.escalateCount ? '或 ≥' + proto.escalateCount + ' ' + (proto.field === 'count' ? '次' : '天') : '') + '）→ 升級' + (level === 'high' ? ' HIGH（CTCAE grade 3）' : '') + '、通知研究人員' });
      var reply = '您的「' + proto.name + '」聽起來比較嚴重（嚴重度 ' + score + '/10' + fieldTxt + '）。' + (level === 'high' ? data.safetyText.escalation_high_note : '') + data.safetyText.escalation_suffix_web;
      var resp = { reply: reply, sources: [], emergency: true, level: level, keywords: [proto.key], quality: 'assessment_escalated', trace: trace };
      s.messages.push({ role: 'bot', text: reply, ts: now(), resp: resp });
      return resp;
    }
    if (!proto.escalates) trace.push({ step: '② 症狀評估', result: proto.name + ' ' + score + '/10；此症狀永不升級（心理支持）→ 衛教' });
    else trace.push({ step: '② 症狀評估', result: proto.name + ' ' + score + '/10' + fieldTxt + '，未達門檻 → 衛教' });
    var lead = '了解了，您的「' + proto.name + '」嚴重度是 ' + score + '/10。以下提供一些照護建議：\n\n';
    return ragAnswer(s, proto.name + '的自我照顧與注意事項。' + d.question, proto.onc, lead, trace, flag, data, mediumAlert);
  }

  function ragAnswer(s, query, code, lead, trace, flag, data, mediumAlert) {
    var docs = retrieve(query, data, { code: code });
    var good = docs.filter(function (d) { return d.score >= MIN_SCORE; });
    trace.push({ step: '③ 檢索', result: (code ? '鎖定 ' + code + '；' : '') + (docs.length ? docs.slice(0, 3).map(function (d) { return d.code + '／' + d.section + '（' + d.score + '）'; }).join('、') : '無結果') });
    if (!good.length) {
      trace.push({ step: '④ 品質閘', result: '無合格來源（<' + MIN_SCORE + '）→ 不進 LLM，固定轉介文字' });
      return finish(s, data.safetyText.deflect, [], 'deflected_no_source', trace, flag, mediumAlert);
    }
    var text = compose(good, s.patient.tone, data.safetyText.stop_drug_phrase);
    if (text.indexOf('止痛') !== -1) text += data.safetyText.painkiller_note;
    trace.push({ step: '④ 生成', result: '規則組裝（' + s.patient.tone + ' 語氣）；正式版由 LLM 依病患年齡／教育程度改寫' });
    trace.push({ step: '⑤ 品質閘', result: 'grounded（有來源、未自述無法回答）' });
    var sources = [];
    good.forEach(function (d) { var k = d.code + ' ' + d.topic; if (sources.indexOf(k) === -1) sources.push(k); });
    return finish(s, lead + text, sources.slice(0, 2), 'grounded', trace, flag, mediumAlert);
  }

  function finish(s, reply, sources, quality, trace, flag, mediumAlert) {
    mediumAlert();
    var resp = { reply: reply, sources: sources, emergency: false, level: flag.severity, keywords: flag.keywords, quality: quality, trace: trace };
    s.messages.push({ role: 'bot', text: reply, ts: now(), resp: resp });
    return resp;
  }

  // ── 測驗（quiz.py）───────────────────────────────────────────
  function quizQuestions(data, onc) {
    var d = data.quiz[onc];
    if (!d) return null;
    return { onc: onc, topic: d.topic, questions: d.questions.map(function (q) {
      return { n: q.n, type: q.type, text: q.text, options: q.type === 'mc' ? q.options : ['是 (O)', '否 (X)'] };
    }) };
  }
  function quizScore(session, data, onc, answers, phase) {
    var d = data.quiz[onc];
    if (!d) return null;
    var details = [], correct = 0;
    d.questions.forEach(function (q) {
      var your = String(answers[q.n] || '').trim().toUpperCase(), ok = your === String(q.answer).toUpperCase();
      if (ok) correct++;
      details.push({ n: q.n, your: your, answer: q.answer, correct: ok, text: q.text });
    });
    session.quiz.push({ ts: now(), onc: onc, phase: phase, score: correct, total: d.questions.length });
    log(session, 'quiz_submit', { onc: onc, phase: phase, score: correct });
    return { onc: onc, topic: d.topic, phase: phase, score: correct, total: d.questions.length, details: details };
  }

  var Engine = {
    screenRedFlag: screenRedFlag, detectSymptom: detectSymptom, parseSeverity: parseSeverity,
    extractCount: extractCount, retrieve: retrieve, compose: compose, createSession: createSession,
    chat: chat, quizQuestions: quizQuestions, quizScore: quizScore, protocolsOf: protocolsOf,
    MIN_SCORE: MIN_SCORE, highReply: highReply, normalizeText: normalizeText
  };
  if (typeof module !== 'undefined' && module.exports) module.exports = Engine;
  else root.DemoEngine = Engine;
})(typeof window !== 'undefined' ? window : this);
