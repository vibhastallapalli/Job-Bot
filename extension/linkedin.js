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
  const D_LOCATION = [".job-details-jobs-unified-top-card__primary-description-without-tagline span", ".job-details-jobs-unified-top-card__bullet", ".jobs-unified-top-card__bullet"];
  const D_DESC = ["#job-details", ".jobs-description-content__text", ".jobs-description__content", ".job-description"];
  const D_APPLY_BTN = [".jobs-apply-button--top-card", "button.jobs-apply-button", "a.jobs-apply-button", "button.jobs-s-apply"];
  const D_META = [".job-details-jobs-unified-top-card__tertiary-description-container", "span.tvm__text", ".job-details-jobs-unified-top-card__applicant-count"];

  const sentCards = new Set();   // job ids already shipped as a card
  const sentDetail = new Set();  // job ids already shipped with a description
  let enabled = true;

  const text = (root, sels) => {
    for (const s of sels) {
      const t = root?.querySelector(s)?.innerText?.trim();
      if (t) return t;
    }
    return null;
  };

  const jobUrl = (id) => `https://www.linkedin.com/jobs/view/${id}/`;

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
    if (!id || sentCards.has(id)) return null;
    let link = null;
    for (const s of CARD_LINK) { link = card.querySelector(s); if (link) break; }
    // The visible title is duplicated in a visually-hidden span, so innerText
    // comes back doubled — aria-label is clean, first line is the fallback.
    const title = link?.getAttribute("aria-label")?.trim() || link?.innerText?.trim().split("\n")[0] || null;
    if (!title) return null;
    sentCards.add(id);
    return {
      url: jobUrl(id),
      title,
      company: text(card, CARD_COMPANY),
      location: text(card, CARD_LOCATION),
      // Cards only ever say "Easy Apply", never the opposite — null means
      // unknown, and the server keeps whatever it already had.
      easy_apply: /easy apply/i.test(card.innerText) || null,
    };
  }

  function readDetail() {
    const id = new URL(location.href).searchParams.get("currentJobId")
      || location.pathname.match(/\/jobs\/view\/(\d+)/)?.[1];
    if (!id || sentDetail.has(id)) return null;

    const pane = document.querySelector(".jobs-search__job-details, .job-view-layout, .jobs-details") || document;
    const description = text(pane, D_DESC);
    if (!description) return null; // panel still loading

    let applyBtn = null;
    for (const s of D_APPLY_BTN) { applyBtn = pane.querySelector(s); if (applyBtn) break; }
    const btnText = (applyBtn?.innerText || "").toLowerCase();
    const easy = btnText.includes("easy apply");
    // Offsite applies are sometimes a plain link; when they are not, the
    // destination only exists after a click, so leave it for later.
    const applyHref = applyBtn?.tagName === "A" ? applyBtn.href
      : applyBtn?.querySelector("a")?.href || null;

    sentDetail.add(id);
    return {
      url: jobUrl(id),
      title: text(pane, D_TITLE),
      company: text(pane, D_COMPANY),
      location: text(pane, D_LOCATION)?.split("·")[0].trim() || null,
      description: description.slice(0, 20000),
      applicant_count: applicants(text(pane, D_META)),
      easy_apply: applyBtn ? easy : null,
      apply_url: easy ? null : applyHref,
    };
  }

  function scan() {
    if (!enabled) return;
    const jobs = [];
    for (const card of document.querySelectorAll(CARD)) {
      const job = readCard(card);
      if (job) jobs.push(job);
    }
    const detail = readDetail();
    if (detail) jobs.push(detail);
    if (jobs.length) chrome.runtime.sendMessage({ type: "jobs", jobs });
  }

  let timer = null;
  const schedule = () => {
    clearTimeout(timer);
    timer = setTimeout(scan, 800); // LinkedIn mutates constantly; batch it
  };

  chrome.storage.local.get({ enabled: true }, (s) => {
    enabled = s.enabled;
    schedule();
  });
  chrome.storage.onChanged.addListener((changes) => {
    if (changes.enabled) enabled = changes.enabled.newValue;
  });

  new MutationObserver(schedule).observe(document.body, { childList: true, subtree: true });
})();
