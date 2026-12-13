"use strict";

// Every value from the server is inserted with textContent, never as HTML.
const REFRESH_MS = 10000;
const money = new Intl.NumberFormat("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const when = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
const REASONS = {
  INSUFFICIENT_FUNDS: (p) => "not enough money in " + p.debit_account,
};
const KINDS = { PAYMENT: "Deposit", TRANSFER: "Transfer" };
const FLAGS = {
  DUPLICATE_PAYOUT: "Same payee, same amount, minutes apart",
  VELOCITY_SPIKE: "Unusually many payouts this hour",
};
const NOTES = {
  LATE_SETTLEMENT: "The bank settled it later than its terms allow",
  MISSING_IN_SETTLEMENT: "Missing from the bank's files for longer than its terms allow",
};
const EXCEPTIONS = {
  MISSING_INTERNALLY: "for no payment of ours",
  AMBIGUOUS_MATCH: "matching more than one payment",
  AMOUNT_MISMATCH: "with a different amount",
  DUPLICATE_SETTLEMENT: "for a payment already settled",
  LATE_SETTLEMENT: "settled late",
  MISSING_IN_SETTLEMENT: "payments missing",
};
let seen = null;

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function amount(minor) {
  return money.format(minor / 100);
}

function line(account, debit, credit) {
  const row = el("div", "line" + (credit ? " credit" : ""));
  row.append(el("span", "account", account), el("span", "figure", debit ? amount(debit) : ""),
    el("span", "figure", credit ? amount(credit) : ""));
  return row;
}

function outcome(p) {
  if (p.state === "ACCEPTED") return el("p", "outcome waiting", "Waiting for the posting worker");
  if (p.state === "REJECTED") {
    const reason = REASONS[p.error_code];
    return el("p", "outcome refused", "Refused: " + (reason ? reason(p) : p.error_code));
  }
  if (p.state === "FAILED") return el("p", "outcome refused", "Failed: every posting attempt ended in an error");
  const seconds = (Date.parse(p.posted_at) - Date.parse(p.accepted_at)) / 1000;
  const posted = "Posted " + seconds.toFixed(1) + " s after it was accepted";
  if (p.state === "AWAITING_SETTLEMENT") return el("p", "outcome", posted + "; waiting for the bank's file");
  if (p.state === "MISMATCHED") return el("p", "outcome refused", posted + "; the bank's file has a different amount, held for review");
  if (p.state === "RETURNED") return el("p", "outcome refused", posted + "; never settled, so a reviewer and an approver returned it");
  if (!p.settlement) return el("p", "outcome", posted);
  const fee = p.settlement.fee_minor ? ", less a bank fee of " + amount(p.settlement.fee_minor) + " posted to fees" : "";
  const how = p.settlement.method === "UNREFERENCED" ? " (matched by amount and date)" : "";
  return el("p", "outcome", posted + "; settled by the bank's file" + how + fee);
}

function entry(p, fresh) {
  const item = el("article", "entry" + (p.flags.length ? " flagged" : "") + (fresh ? " fresh" : ""));
  const head = el("div", "head");
  const time = el("time", "date", when.format(new Date(p.accepted_at)));
  time.dateTime = p.accepted_at;
  const what = p.kind === "PAYOUT" ? "Payout to " + p.counterparty : KINDS[p.kind] || p.kind;
  head.append(time, el("h2", "what", what + ", " + p.currency));
  item.append(head);

  const lines = el("div", "lines");
  if (p.lines.length) {
    for (const l of p.lines) {
      lines.append(l.direction === "DEBIT" ? line(l.account, l.amount_minor, 0) : line(l.account, 0, l.amount_minor));
    }
  } else {
    lines.classList.add("unposted");
    lines.append(line(p.debit_account, p.amount_minor, 0), line(p.credit_account, 0, p.amount_minor));
  }
  item.append(lines, outcome(p));

  if (p.settlement_notes.length) {
    const note = el("aside", "note");
    note.append(el("strong", "", "Settlement exception"));
    for (const n of p.settlement_notes) note.append(el("span", "", NOTES[n] || n));
    item.append(note);
  }
  if (p.open_cases.length) {
    const n = p.open_cases.length;
    item.append(el("p", "outcome waiting", n + (n === 1 ? " case" : " cases") + " open, waiting for a person to decide"));
  }
  if (p.flags.length) {
    const note = el("aside", "note");
    note.append(el("strong", "", "Flagged for review"));
    for (const f of p.flags) {
      note.append(el("span", "", f.startsWith("MODEL ") ? "Unusual for this account (model score " + f.slice(6) + ")" : FLAGS[f] || f));
    }
    item.append(note);
  }
  return item;
}

function file(f) {
  const item = el("li", "file");
  const exceptions = Object.entries(f.exceptions).map(([kind, n]) => n + " " + (EXCEPTIONS[kind] || kind));
  const summary = f.lines + (f.lines === 1 ? " line" : " lines") + ", " + f.matched + " matched" +
    (exceptions.length ? "; exceptions: " + exceptions.join(", ") : "") +
    (f.reconciled ? "" : "; reconciling");
  item.append(el("span", "file-ref", f.batch_ref), el("span", "date", f.value_date), el("span", "file-summary", summary));
  return item;
}

async function refresh() {
  const status = document.getElementById("status");
  try {
    const response = await fetch("/demo/activity", { headers: { Accept: "application/json" } });
    if (!response.ok) throw new Error(String(response.status));
    const { payments, files } = await response.json();
    document.getElementById("files").replaceChildren(...files.map(file));
    const journal = document.getElementById("journal");
    journal.querySelectorAll(".entry, .empty").forEach((node) => node.remove());
    if (!payments.length) journal.append(el("p", "empty", "No payments yet. The first arrives within a couple of minutes."));
    const keys = payments.map((p) => p.id);
    for (const [i, p] of payments.entries()) journal.append(entry(p, seen !== null && !seen.has(keys[i])));
    seen = new Set(keys);
    status.textContent = "Showing the latest " + payments.length + " payments. Updates every 10 seconds.";
  } catch {
    status.textContent = "Could not reach the journal. Retrying in 10 seconds.";
  }
}

refresh();
setInterval(refresh, REFRESH_MS);
