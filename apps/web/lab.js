const byId = id => document.getElementById(id);
const paragraph = (node, text) => { const p = document.createElement('p'); p.textContent = text; node.append(p); };
const evidence = (node, label, id) => {
  const details = document.createElement('details'), summary = document.createElement('summary');
  summary.textContent = label; details.append(summary); paragraph(details, id); node.append(details);
};
const SERVICE_PROVENANCE = { CHAIN_OBSERVED: 'قراءة من الشبكة', PINNED_FIXTURE: 'لقطة محفوظة (ليست حالة حية)',
  FORK_SIMULATED: 'محاكاة fork', ASSUMED_INPUT: 'مدخلات مفترضة — ليست دليلًا' };
const SERVICE_STATUS = { ok: 'مكتمل', incomplete: 'غير مكتمل', 'source-unavailable': 'المصدر غير متاح',
  invalid: 'التقرير المحفوظ فشل التحقق — لم تُستخدم بيانات بديلة', 'no-report': 'لا يوجد تقرير بعد' };
const SUMMARY_LABELS = { positions: 'المراكز', ready: 'جاهزة بلا مخزون', approaching: 'تقترب من الحد', claims: 'مطالبات سابقة',
  topSenderSharePct: 'حصة أكبر منفذ %', claimsWithoutInventory: 'عمليات بلا مخزون', medianNetNative: 'وسيط الصافي (عملة الشبكة)', worstLevel: 'أسوأ مستوى', liquidatable: 'قابلة للتصفية', critical: 'حرجة',
  danger: 'خطر', watch: 'مراقبة', unknown: 'مجهولة',
  liquidations: 'تصفيات مختبرة', alertedInTimeShare: 'سبقها تنبيه بساعة', gatePassed: 'اجتازت البوابة', controls: 'عينة ضابطة',
  controlDangerShare: 'تنبيه خطر بلا تصفية', tokens: 'توكنات', highRisk: 'خطر مرتفع', bad: 'توكنات مصيدة في العينة',
  users: 'مستخدمون', watches: 'عناوين تحت المراقبة', sent: 'رسائل أُرسلت', sendFailures: 'فشل إرسال', readFailures: 'فشل قراءة',
  detectionRate: 'نسبة الكشف', falseAlarmRate: 'إنذار خاطئ',
  fills: 'تحويلات منفذة', relayers: 'منفذون', topSharePct: 'حصة الأكبر %', topThreeSharePct: 'حصة أكبر ثلاثة %',
  entries: 'قيود', unknownEntries: 'قيود مجهولة القيمة', netUsd: 'الصافي بالدولار',
  chainsWatched: 'شبكات تحت المراقبة', chainsRead: 'شبكات قُرئت حتى آخر بلوك', chainsWithLauncher: 'شبكات عليها عقد الإطلاق',
  rewardContracts: 'عقود تدفع للمستدعي', deploymentAlerts: 'تنبيهات نشر' };
const LEVEL_LABELS = { NO_DEBT: 'بلا دين', SAFE: 'آمن', WATCH: 'مراقبة', DANGER: 'خطر', CRITICAL: 'حرج',
  LIQUIDATABLE: 'قابل للتصفية', UNKNOWN: 'مجهول' };
const summaryValue = (key, value) => value === null || value === undefined ? 'مجهول'
  : key === 'worstLevel' ? LEVEL_LABELS[value] ?? 'غير معتمد'
  : typeof value === 'boolean' ? (value ? 'نعم' : 'لا') : value;
function age(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return 'مجهول';
  if (seconds < 3600) return `${Math.floor(seconds / 60)} دقيقة`;
  if (seconds < 172800) return `${Math.floor(seconds / 3600)} ساعة`;
  return `${Math.floor(seconds / 86400)} يوم`;
}
async function refreshServices() {
  const node = byId('services'), status = byId('services-status');
  node.replaceChildren(); status.textContent = 'جارٍ قراءة تقارير الخدمات…';
  try {
    const response = await fetch('/api/services', { cache: 'no-store' });
    if (!response.ok) throw new Error('unavailable');
    const body = await response.json();
    if (!Array.isArray(body.services) || body.executionEnabled !== false) throw new Error('invalid');
    for (const service of body.services) {
      if (service.executionEnabled !== false) continue;
      const card = document.createElement('article');
      const heading = document.createElement('h3'); heading.textContent = service.title ?? service.id; card.append(heading);
      paragraph(card, SERVICE_STATUS[service.status] ?? 'حالة غير معتمدة');
      if (service.available) {
        paragraph(card, `المصدر: ${SERVICE_PROVENANCE[service.provenance] ?? 'غير معتمد'}`);
        paragraph(card, `${service.freshness === 'fresh' ? 'حديث' : 'قديم — لا يمثل الحالة الحالية'} — عمر البيانات ${age(service.ageSeconds)}`);
        const rows = Object.entries(service.summary ?? {}).filter(([key]) => key in SUMMARY_LABELS);
        if (rows.length) paragraph(card, rows.map(([key, value]) => `${SUMMARY_LABELS[key]}: ${summaryValue(key, value)}`).join(' — '));
        if (Array.isArray(service.caveats) && service.caveats.length) {
          const details = document.createElement('details'), summary = document.createElement('summary');
          summary.textContent = 'حدود التقرير'; details.append(summary);
          for (const caveat of service.caveats) paragraph(details, caveat);
          card.append(details);
        }
      }
      if (service.lastAttempt) paragraph(card, `آخر محاولة (${service.lastAttempt.generatedAt}): ${SERVICE_STATUS[service.lastAttempt.status] ?? 'فشلت'}`);
      evidence(card, 'معرّف الخدمة', service.id);
      node.append(card);
    }
    status.textContent = body.services.length ? 'تقارير الخدمات تم التحقق منها. ليست توصيات تنفيذ.' : 'لا توجد تقارير خدمات بعد.';
  } catch {
    node.replaceChildren();
    status.textContent = 'تقارير الخدمات غير متاحة أو تعذر التحقق منها. لم تُستخدم بيانات بديلة.';
  }
}
async function refresh() {
  refreshServices();
  byId('reload').disabled = true;
  byId('datasets').replaceChildren(); byId('experiments').replaceChildren();
  byId('bots').replaceChildren();
  byId('status').textContent = 'جارٍ التحقق من البيانات وإعادة الحساب…';
  try {
    const responses = await Promise.all(['/api/lab/datasets', '/api/lab/experiments', '/api/bots'].map(url => fetch(url, { cache: 'no-store' })));
    if (responses.some(r => !r.ok)) throw new Error('unavailable');
    const [datasets, experiments, bots] = await Promise.all(responses.map(r => r.json()));
    if (!Array.isArray(datasets.items) || !Array.isArray(experiments.items) || !Array.isArray(bots.bots) || !Array.isArray(bots.tasks)) throw new Error('invalid');
    const states = { 'research-evidence-available': 'أدلة بحث محفوظة', 'awaiting-data': 'بانتظار بيانات', 'awaiting-integration': 'بانتظار استكمال الدمج',
      'protocol-ineligible': 'العقد المحدد غير مؤهل للمطالبة عند البلوك المحفوظ' };
    const implementations = { 'integrated-analysis': 'تحليل مدمج', 'adapter-available': 'موصّل أولي متاح', 'source-reviewed': 'تم فحص المصدر' };
    const taskNames = { 'review-route-evidence': 'مراجعة أدلة المسارات', 'collect-pinned-pools': 'جمع حالة البوولز',
      'review-depth-and-hedge-identity': 'مراجعة العمق وهوية التحوّط', 'collect-spot-perp-depth': 'جمع عمق طرفي السوق',
      'freeze-prospective-carry-policy': 'تثبيت سياسة تجربة التمويل', 'collect-funding-history': 'جمع تاريخ التمويل',
      'prepare-offline-model-and-context': 'تجهيز نموذج Kronos وبياناته', 'review-public-feed-adapter': 'مراجعة موصّل أسواق التوقعات',
      'review-protocol-claims': 'فحص مكافآت البروتوكول وتكلفة اقتناصها',
      'select-active-protocol': 'اختيار هدف نشط والتحقق منه قبل استكمال البحث' };
    for (const bot of bots.bots) {
      const card = document.createElement('article');
      const heading = document.createElement('h3'); heading.textContent = bot.name; card.append(heading);
      paragraph(card, bot.purpose);
      paragraph(card, `${implementations[bot.implementation]} — ${states[bot.status]}`);
      paragraph(card, `مراجع الأدلة ${bot.evidenceIds.length} — صافي الربح غير مثبت`);
      if (bot.worker) {
        const worker = bot.worker;
        const labels = { 'awaiting-data': 'بانتظار التقاط بيانات', 'source-unavailable': 'المصدر العام غير متاح',
          'rejected-evidence': 'القراءة مرفوضة بسبب التوقيت — لا توجد فرصة معتمدة',
          'illustrative-only': 'عينة وهمية للاختبار فقط', 'stale-evidence': 'بيانات قديمة — لا تمثل فرصة حالية',
          'read-only-evidence': 'قراءة حديثة — التنفيذ والربح غير مثبتين' };
        paragraph(card, labels[worker.status] ?? 'حالة غير معتمدة');
        if (worker.viability) {
          const drawStates = { unverified: 'نافذة المطالبة لم تُفحص', shutdown: 'العقد المحدد متوقف عند البلوك المحفوظ — لا مطالبات معتمدة',
            'no-awarded-draw': 'لا يوجد سحب مُعلن', 'claim-window-expired': 'نافذة المطالبة منتهية',
            'claim-window-open': 'نافذة المطالبة مفتوحة عند البلوك المحفوظ؛ التنفيذ غير مثبت' };
          paragraph(card, drawStates[worker.viability.status] ?? 'حالة السحب غير معتمدة');
        }
        if (worker.coverage) paragraph(card, `تم فحص ${worker.coverage.seedsChecked} ترشيحات محدودة؛ التغطية ليست شاملة.`);
        if (worker.coverage?.discovery) {
          const d = worker.coverage.discovery;
          paragraph(card, `اكتشاف من ${d.eventsObserved} أحداث سابقة: ${d.addedSeeds} ترشيحات إضافية بين بلوك ${d.fromBlock} و${d.toBlock}. عينة من فائزين سابقين وليست كل الحسابات المؤهلة.`);
        }
        for (const batch of worker.batches) {
          paragraph(card, `Tier ${batch.tier} — ${batch.claims} مطالبات — مكافأة مشروطة ${batch.quotedRewardAtomic} بوحدة WETH wei`);
          paragraph(card, batch.scenario.netAtomic === null ? 'التكاليف ناقصة؛ الصافي مجهول.' :
            `سيناريو بافتراض نجاح المطالبات: ${batch.scenario.netAtomic}؛ مع مضاعفة التكاليف: ${batch.scenario.doubledCostNetAtomic}. ليس ربحًا محققًا.`);
        }
      }
      for (const next of bots.tasks.filter(task => task.botId === bot.id)) {
        evidence(card, taskNames[next.kind], next.reasons.join(' · '));
      }
      byId('bots').append(card);
    }
    for (const d of [...datasets.items].sort((a, b) => b.capturedAtMs - a.capturedAtMs)) {
      const card = document.createElement('article');
      if (d.kind === 'market-snapshot') {
        paragraph(card, 'لقطة سوق عامة — قراءة فقط');
        paragraph(card, new Date(d.capturedAtMs).toISOString());
        for (const market of d.markets) paragraph(card, `${market.symbol} — ${market.spot ? 'spot' : 'perpetual'} — ID: ${market.id}`);
        paragraph(card, `${d.quality.requests} طلبات — زمن الاستجابة p50: ${d.quality.latencyP50Ms} ms، p95: ${d.quality.latencyP95Ms} ms`);
        for (const book of d.quality.books) paragraph(card, `${book.coin}: ${book.reason ? `مرفوضة — ${book.reason}` : 'اجتازت فحص الهوية والتوقيت والبنية'}؛ عمر اللقطة: ${book.ageMs ?? 'مجهول'} ms`);
        for (const pair of d.quality.candidatePairs ?? []) paragraph(card, `مجموعة رموز ${pair.candidateSymbolGroup}: فرق توقيت المصدر بين الطرفين ${pair.sourceSkewMs ?? 'مجهول'} ms؛ تكافؤ التحوّط غير مثبت.`);
        paragraph(card, d.quality.captureMode === 'parallel-2' ? 'التقاط بطلبين متوازيين؛ تزامن حالة السوق غير مثبت.' : 'التقاط متتابع؛ اللقطات ليست متزامنة.');
        paragraph(card, 'تكافؤ الأصل والتكاليف غير مثبتين؛ صافي الربح مجهول.');
        evidence(card, 'هوية البيانات', d.id); byId('datasets').append(card); continue;
      }
      paragraph(card, `${d.asset} — ${d.intervals} فترة تمويل`);
      paragraph(card, `${new Date(d.startMs).toISOString()} → ${new Date(d.endMs).toISOString()}`);
      paragraph(card, `المصدر: ${d.source}`); evidence(card, 'هوية البيانات', d.id);
      byId('datasets').append(card);
    }
    for (const e of [...experiments.items].sort((a, b) => a.asset.localeCompare(b.asset) || b.result.intervals - a.result.intervals || Number(a.experiment.capitalUsd) - Number(b.experiment.capitalUsd))) {
      const card = document.createElement('article');
      paragraph(card, `${e.asset} — رأس مال افتراضي ${e.experiment.capitalUsd} USD`);
      paragraph(card, `${e.result.intervals} ساعة — تشخيص تاريخي`);
      paragraph(card, 'القرار: أدلة غير كافية. صافي الربح والعائد والتراجع: غير محسوبة.');
      paragraph(card, `التمويل المطبع: ${Number(e.result.normalizedShortFundingBps).toFixed(4)} نقطة أساس، وليس ربحًا صافيًا.`);
      paragraph(card, 'ينقص: أسعار spot وperp المتزامنة، تكاليف التنفيذ، الضمان، واختبار مستقل ومتابعة أمامية.');
      evidence(card, 'هوية التجربة', e.id); byId('experiments').append(card);
    }
    byId('status').textContent = datasets.items.length ? 'تم التحقق وإعادة الحساب. النتائج تاريخية وليست توصيات تنفيذ.' : 'لا توجد بيانات مختبر مستوردة بعد.';
  } catch {
    byId('datasets').replaceChildren(); byId('experiments').replaceChildren();
    byId('bots').replaceChildren();
    byId('status').textContent = 'الأدلة غير متاحة أو تعذر التحقق منها. لم تُستخدم بيانات بديلة.';
  } finally { byId('reload').disabled = false; }
}
byId('reload').addEventListener('click', refresh); refresh();
