// Watches the LinkedIn jobs page you are browsing and ships whatever it has
// already loaded to JobBot. No clicking, no scrolling, no navigation — the
// bot behaviour is what got the account flagged in the first place.
//
// Selectors mirror modules/jobs/jobs_linkedin.py; LinkedIn renames classes
// every few months, so each field tries a list and takes the first hit.
(() => {
  const CARD = "li[data-occludable-job-id], li.scaffold-layout__list-item, li.jobs-search-results__list-item";
  const CARD_LINK = ["a.job-card-list__title--link", "a.job-card-container__link", ".job-card-list__title a", "a[href*='/jobs/view/']"];
  const CARD_COMPANY = [".artdeco-entity-lockup__subtitle", ".job-card-container__primary-description", ".job-card-container__company-name"];
  const CARD_LOCATION = [".artdeco-entity-lockup__caption li", "ul.job-card-container__metadata-wrapper li", "li.job-card-container__metadata-item", ".job-card-container__metadata-item"];

  const D_TITLE = ["h1.job-details-jobs-unified-top-card__job-title", ".job-details-jobs-unified-top-card__job-title", ".jobs-unified-top-card__job-title", "h1.t-24.t-bold"];
  const D_COMPANY = ["a.job-details-jobs-unified-top-card__company-name-link", ".job-details-jobs-unified-top-card__company-name", ".jobs-unified-top-card__company-name a"];
  // The whole metadata strip, not its first span: locationOf picks the location
  // out of it by content, so the order of the spans inside stops mattering.
  const D_LOCATION = [".job-details-jobs-unified-top-card__primary-description-without-tagline", ".job-details-jobs-unified-top-card__primary-description-container", ".jobs-unified-top-card__primary-description", ".job-details-jobs-unified-top-card__bullet", ".jobs-unified-top-card__bullet"];
  const D_DESC = ["#job-details", ".jobs-description-content__text", ".jobs-description__content", ".job-description"];
  const D_APPLY_BTN = [".jobs-apply-button--top-card", "button.jobs-apply-button", "a.jobs-apply-button", "button.jobs-s-apply"];
  const D_META = [".job-details-jobs-unified-top-card__tertiary-description-container", "span.tvm__text", ".job-details-jobs-unified-top-card__applicant-count"];
  // Older surfaces still wrap the detail pane in one of these. The current
  // search page hashes every class on the way down, so none of them match and
  // the only landmarks left are the two things LinkedIn cannot hash: the
  // selected job's own /jobs/view/<id> link and the "About the job" heading.
  const PANE = ".jobs-search__job-details, .job-view-layout, .jobs-details";
  const ABOUT = "about the job";
  const MAX_WALK = 12;   // the live pane sits ~9 ancestors above its title link

  // The script loads on every LinkedIn page, because Chrome only evaluates a
  // content script's match pattern when a document is created — a pushState
  // from /feed into /jobs would never inject one scoped to /jobs/*, leaving
  // capture silently dead until a manual refresh. Loading everywhere and
  // gating here costs a debounced no-op scan on other pages and means capture
  // starts the moment the tab enters Jobs. Nothing is read from, or sent
  // about, any other LinkedIn page: both scan() and flush() check this.
  const onJobs = () => /^\/jobs(\/|$)/.test(location.pathname);

  // ── Delivery state ──────────────────────────────────────────────────────
  // At-least-once. A job counts as delivered only once Flask acknowledges it;
  // until then it sits in the outbox and is retried. The server upserts on a
  // URL derived from the job id, so re-delivering a payload converges on the
  // same row — a duplicate costs nothing, a dropped card costs a re-scroll.
  const MAX_BATCH = 200;    // must stay <= the server's cap, which rejects more
  const MAX_QUEUE = 500;    // ponytail: in-memory only, oldest dropped past this
  const BASE_RETRY = 5000;
  const MAX_RETRY = 60000;

  // Card title/company kept for every job whose card we have read, so a detail
  // pane with no id in its DOM can still be checked against something. Grows
  // with the page session only; a couple of short strings per job.
  const known = new Map();       // url -> {title, company} as the card had them
  const outbox = new Map();      // url -> payload waiting to be delivered
  const cardDone = new Set();    // urls whose card fields Flask has stored
  const detailDone = new Set();  // urls whose description Flask has stored
  let inflight = null;           // the batch currently being POSTed
  let retryTimer = null;
  let retryDelay = BASE_RETRY;
  // Off until you say otherwise. The service worker clears the flag on every
  // browser start as well, so an enable covers one browsing session; this
  // default is what covers the case where the worker never woke up.
  let enabled = false;
  let dropped = 0;         // jobs evicted at the queue ceiling, shown in the popup

  // Newly extracted values win; null never overwrites something already held.
  // (`!= null` keeps false and 0 — easy_apply: false must beat a card's true.)
  const merge = (base, extra) => {
    const out = { ...base };
    for (const k in extra) if (extra[k] != null) out[k] = extra[k];
    return out;
  };

  // What we already hold for a job, queued or mid-POST. A card in flight must
  // not hide a description that loads while it is out, so the detail gate
  // asks about the description specifically rather than about the job.
  const heldFor = (url) => outbox.get(url) || (inflight && inflight.get(url));

  const text = (root, sels) => {
    for (const s of sels) {
      const t = root?.querySelector(s)?.innerText?.trim();
      if (t) return t;
    }
    return null;
  };

  const jobUrl = (id) => `https://www.linkedin.com/jobs/view/${id}/`;

  // First meaningful segment of a name, normalised for comparison, so that
  // "AMD · 10,001+ employees" and "AMD\n" both reduce to "amd".
  const identity = (s) => (s || "").split(/[·•\n]/)[0].replace(/\s+/g, " ").trim().toLowerCase();

  // LinkedIn's metadata strip reads "Markham, ON · 2 weeks ago · 31 applicants",
  // but some variants lead with the company and some wrap each part in its own
  // span. Picking by position is what let "AMD" get stored as a location, so
  // pick by content: the first segment that is not the company, not a date and
  // not a count. Nothing qualifies -> null, and the card's value survives the
  // server's COALESCE. A renamed class must cost a field, never corrupt one.
  const locationOf = (raw, company) => {
    if (!raw) return null;
    const co = identity(company);
    for (const seg of raw.split(/[·•|\n]/)) {
      const s = seg.replace(/\s+/g, " ").trim();
      if (!s) continue;
      if (co && identity(s) === co) continue;
      // Word boundaries matter here: "Chicago, IL" must not read as "ago".
      if (/\b(ago|just now|reposted|posted)\b/i.test(s)) continue;
      if (/\b(applicant|people clicked|viewer|alumni|employee|follower)/i.test(s)) continue;
      if (/^(easy apply|promoted|actively (hiring|reviewing)|be among)/i.test(s)) continue;
      return s;
    }
    return null;
  };

  // "Over 200 applicants" / "Be among the first 25 applicants" / "47 applicants"
  const applicants = (s) => {
    if (!s) return null;
    const m = s.toLowerCase().match(/(?:over|first)?\s*(\d+)\s+applicant/);
    return m ? parseInt(m[1], 10) : null;
  };

  const cardId = (card) => {
    if (card.dataset.occludableJobId) return card.dataset.occludableJobId;
    const href = card.querySelector("a[href*='/jobs/view/']")?.getAttribute("href") || "";
    return href.match(/\/jobs\/view\/(\d+)/)?.[1] || null;
  };

  function readCard(card) {
    const id = cardId(card);
    if (!id) return null;
    const url = jobUrl(id);
    if (cardDone.has(url) || heldFor(url)) return null;
    let link = null;
    for (const s of CARD_LINK) { link = card.querySelector(s); if (link) break; }
    // The visible title is duplicated in a visually-hidden span, so innerText
    // comes back doubled — aria-label is clean, first line is the fallback.
    const title = link?.getAttribute("aria-label")?.trim() || link?.innerText?.trim().split("\n")[0] || null;
    if (!title) return null;
    const company = text(card, CARD_COMPANY);
    known.set(url, { title, company });
    return {
      url,
      title,
      company,
      location: locationOf(text(card, CARD_LOCATION), company),
      // Cards only ever say "Easy Apply", never the opposite — null means
      // unknown, and the server keeps whatever it already had.
      easy_apply: /easy apply/i.test(card.innerText) || null,
    };
  }

  // Scoped to the top card on purpose: the similar-jobs rail lower down the
  // pane also carries data-job-id, and vouching with one of those would
  // confirm the wrong job. No witness here falls through to the card check
  // rather than widening the search.
  const paneWitness = (pane) => {
    const top = pane.querySelector("[class*='jobs-unified-top-card']");
    if (!top) return null;
    const withId = top.querySelector("[data-job-id]");
    if (withId) return withId.getAttribute("data-job-id");
    const href = top.querySelector("a[href*='/jobs/view/']")?.getAttribute("href") || "";
    return href.match(/\/jobs\/view\/(\d+)/)?.[1] || null;
  };

  // The URL changes the instant you click a card; the pane catches up only
  // when its fetch lands. In between, the pane still shows the previous job
  // in full, so the URL alone cannot say whose description this is — and
  // whatever gets queued first sticks, because heldFor() then blocks re-reads.
  // Make the pane prove its identity before a single field is read from it.
  const paneIsJob = (pane, id, url) => {
    const witness = paneWitness(pane);
    if (witness) return witness === id;
    // No id anywhere in the top card: fall back to the card we already read
    // for this job. Both title and company must agree — one company can post
    // two jobs whose titles share a prefix.
    const card = known.get(url);
    if (!card || !card.title || !card.company) return false;
    return identity(text(pane, D_TITLE)) === identity(card.title)
        && identity(text(pane, D_COMPANY)) === identity(card.company);
  };

  const heads = (root) => [...root.querySelectorAll("h1, h2, h3")];
  const aboutHead = (root) => heads(root).find((h) => identity(h.innerText) === ABOUT);

  // Every anchor pointing at this job proves the job is on screen, but the
  // results list links to it too, and a walk that runs far enough out of a
  // card reaches the layout holding both list and pane — i.e. the previous
  // job's description filed under the new job's id. So stop the moment an
  // ancestor contains job cards: that ancestor is already outside the pane.
  function detailRoot(id) {
    const exact = new RegExp(`/jobs/view/${id}(?:[/?#]|$)`);
    for (const a of document.querySelectorAll(`a[href*='/jobs/view/${id}']`)) {
      if (!exact.test(a.getAttribute("href") || "")) continue;
      for (let n = a.parentElement, i = 0; n && i < MAX_WALK; n = n.parentElement, i++) {
        if (n.querySelector(CARD)) break;
        if (aboutHead(n)) return n;
      }
    }
    return null;
  }

  // The root carries the candidate-insights and company sections as well as
  // the posting — ~9k characters of which the description is a fraction — so
  // take only what lies between "About the job" and whatever heading is next.
  function aboutSection(root) {
    const hs = heads(root);
    const i = hs.findIndex((h) => identity(h.innerText) === ABOUT);
    if (i < 0) return null;
    const all = root.innerText || "";
    const head = hs[i].innerText.trim();
    const from = all.indexOf(head);
    if (from < 0) return null;
    const next = hs[i + 1] ? hs[i + 1].innerText.trim() : "";
    const end = next ? all.indexOf(next, from + head.length) : -1;
    return all.slice(from + head.length, end < 0 ? undefined : end).trim() || null;
  }

  function readDetail() {
    // Path first: /jobs/view/<id> is the document's own identity, while
    // currentJobId is the search page's overlay and can linger from a referrer.
    const id = location.pathname.match(/\/jobs\/view\/(\d+)/)?.[1]
      || new URL(location.href).searchParams.get("currentJobId");
    if (!id) return null;
    const url = jobUrl(id);
    if (detailDone.has(url) || heldFor(url)?.description) return null;

    // No root means no detail capture. Reading the whole document instead put
    // "first match in document order" at the mercy of every other panel on the
    // page, and a wrong value overwrites a right one. Missing beats wrong.
    const pane = document.querySelector(PANE);
    const root = pane || detailRoot(id);
    if (!root) return null;
    // A legacy pane has to prove whose job it is, because it keeps showing the
    // previous one until its fetch lands. An anchor-discovered root needs no
    // second witness: it was found *by* this job's id. Nothing is marked on
    // the way out either way, so a root that has not caught up is simply
    // retried on the next mutation.
    if (pane && !paneIsJob(pane, id, url)) return null;

    const description = text(root, D_DESC) || aboutSection(root);
    if (!description) return null; // panel still loading

    let applyBtn = null;
    for (const s of D_APPLY_BTN) { applyBtn = root.querySelector(s); if (applyBtn) break; }
    const btnText = (applyBtn?.innerText || "").toLowerCase();
    const easy = btnText.includes("easy apply");
    // Offsite applies are sometimes a plain link; when they are not, the
    // destination only exists after a click, so leave it for later.
    const applyHref = applyBtn?.tagName === "A" ? applyBtn.href
      : applyBtn?.querySelector("a")?.href || null;

    const company = text(root, D_COMPANY);
    return {
      url,
      title: text(root, D_TITLE),
      company,
      location: locationOf(text(root, D_LOCATION), company),
      description: description.slice(0, 20000),
      applicant_count: applicants(text(root, D_META)),
      easy_apply: applyBtn ? easy : null,
      apply_url: easy ? null : applyHref,
    };
  }

  function queue(job) {
    if (!job) return;
    outbox.set(job.url, merge(outbox.get(job.url), job));
    // Dropping is silent to the server but not to you: the popup shows the
    // count, because "43 waiting" and "43 waiting, 200 lost" are different
    // situations and only one of them needs JobBot restarted.
    while (outbox.size > MAX_QUEUE) {
      outbox.delete(outbox.keys().next().value);
      dropped++;
    }
  }

  function flush() {
    // Gated on onJobs() too, so leaving Jobs stops the POSTs as well as the
    // reading. A backlog is not dropped — it waits in the outbox and goes out
    // on the first scan after the tab comes back to Jobs.
    if (!enabled || !onJobs() || inflight || !outbox.size) return;
    inflight = new Map([...outbox].slice(0, MAX_BATCH));
    for (const url of inflight.keys()) outbox.delete(url);

    try {
      chrome.runtime.sendMessage({ type: "jobs", jobs: [...inflight.values()] }, (res) => {
        // A service worker that died mid-flight leaves lastError set and res
        // undefined; reading lastError here is also what stops Chrome logging
        // it as unchecked.
        settle(!chrome.runtime.lastError && res?.ok === true);
      });
    } catch (err) {
      // Thrown synchronously when the extension is reloaded under an open tab.
      // Nothing in this page can recover, so hand the batch back and stand down.
      settle(false);
      stop();
    }
  }

  function settle(ok) {
    const batch = inflight;
    inflight = null;
    if (!batch) return;

    if (ok) {
      for (const [url, job] of batch) {
        cardDone.add(url);
        // readDetail never yields a payload without a description, so its
        // presence is what tells us the detail pass is stored.
        if (job.description) detailDone.add(url);
      }
      retryDelay = BASE_RETRY;
      clearRetry();
      report();
      if (outbox.size) flush();   // drain the rest of a chunked batch
      return;
    }

    // Hand the batch back. Anything captured while it was in flight is newer,
    // so it overlays the returning payload rather than the other way round.
    for (const [url, job] of batch) outbox.set(url, merge(job, outbox.get(url)));
    scheduleRetry();
    retryDelay = Math.min(retryDelay * 2, MAX_RETRY);
    report();
  }

  // The observer fires constantly on LinkedIn, but an idle tab with Flask down
  // would otherwise sit on its backlog forever, so failures arm their own timer.
  function scheduleRetry() {
    if (retryTimer) return;
    retryTimer = setTimeout(() => { retryTimer = null; flush(); }, retryDelay);
  }

  function clearRetry() {
    clearTimeout(retryTimer);
    retryTimer = null;
  }

  // Backlog for the popup, so "Flask is down, 43 waiting" needs no devtools.
  const report = () => chrome.storage.local.set({ queued: outbox.size, dropped });

  function stop() {
    enabled = false;
    clearRetry();
    observer.disconnect();
  }

  function scan() {
    if (!enabled || !onJobs()) return;
    for (const card of document.querySelectorAll(CARD)) queue(readCard(card));
    queue(readDetail());
    flush();
  }

  let timer = null;
  const schedule = () => {
    clearTimeout(timer);
    timer = setTimeout(scan, 800); // LinkedIn mutates constantly; batch it
  };

  chrome.storage.local.get({ enabled: false }, (s) => {
    enabled = s.enabled;
    schedule();
  });
  chrome.storage.onChanged.addListener((changes) => {
    if (!changes.enabled) return;
    enabled = changes.enabled.newValue;
    // Off means off now. scan() and flush() both check the flag, so no DOM is
    // read and no POST is sent from this moment; killing the retry timer is
    // what stops an armed backoff firing one afterwards. Nothing is clicked,
    // navigated or sent to LinkedIn either way — there is no code here that
    // could.
    if (!enabled) clearRetry();
  });

  const observer = new MutationObserver(schedule);
  observer.observe(document.body, { childList: true, subtree: true });
})();
