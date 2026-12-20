import { describe, expect, it } from "vitest";

import { LOCALES, type Locale } from "./index";
import en, { type MessageKey } from "./locales/en";

// Import the files themselves: loadLocale/t would hide missing entries behind English fallback.
const catalogs = import.meta.glob<Record<string, string>>("./locales/*.ts", {
  eager: true,
  import: "default",
});
const sourceKeys = Object.keys(en).sort();
// The forecast link and the account balances ship with English and Polish copy. Other locales use t()'s English fallback
// until their translations are available.
const englishFallbackKeys: ReadonlySet<string> = new Set([
  "budget.forecast.linkSchedule",
  "budget.forecast.chooseSchedule",
  "budget.forecast.chooseReference",
  "budget.forecast.noLinkableSchedules",
  "budget.forecast.scheduleLinked",
  "budget.forecast.coveredBySchedule",
  "budget.money.title",
  "budget.money.periodNote",
  "budget.money.loading",
  "budget.money.error",
  "budget.money.account",
  "budget.money.available",
  "budget.money.cameIn",
  "budget.money.updated",
  "budget.money.current",
  "budget.money.cards",
  "budget.money.savings",
  "budget.money.other",
  "budget.money.cardDebt",
  "budget.money.held",
  "budget.money.owed",
  "budget.money.unavailable",
  "budget.money.stale",
  "budget.money.partial",
  "budget.money.countsFor",
  "budget.money.leftNow",
  "budget.money.leftUnknown",
  "budget.money.forLater",
  "budget.money.leftWithoutLater",
  "budget.money.leftNote",
  "budget.money.whose",
  "budget.money.joint",
  "budget.money.holderUnset",
  "budget.money.husband",
  "budget.money.wife",
  "budget.money.holderOther",
  "budget.money.holderName",
  "budget.money.holderSave",
  "budget.money.byHolder",
  "budget.money.note",
]);
const pluralBases = [...new Set(sourceKeys.flatMap((key) => {
  const match = /^(.*)\.(zero|one|two|few|many)$/.exec(key);
  // A standalone label such as rooms.other is not a plural family.
  return match?.[1] !== undefined && `${match[1]}.other` in en ? [match[1]] : [];
}))];

interface IdenticalString {
  value: string;
  locales: "all" | readonly Locale[];
}

// Locales awaiting translations for the compact budget overview.
const overviewPlaceholderLocales: readonly Locale[] = [
  "ar", "bn", "bs", "cs", "da", "de", "el", "es", "fa", "fi", "fil", "fr",
  "ga", "he", "hi", "hr", "hu", "hy", "id", "is", "it", "ja", "ko", "lt",
  "lv", "ms", "my-MM", "nl", "no", "pt", "ro", "ru", "sk", "sq", "sr", "sv",
  "sw", "th", "tr", "uk", "vi", "zh-Hant", "zh",
];

// Locales awaiting translations for the uncategorised panel.
const uncategorisedPlaceholderLocales: readonly Locale[] = [
  "ar", "bn", "bs", "cs", "da", "de", "el", "es", "fa", "fi", "fil", "fr",
  "ga", "he", "hi", "hr", "hu", "hy", "id", "is", "it", "ja", "ko", "lt",
  "lv", "ms", "my-MM", "nl", "no", "pt", "ro", "ru", "sk", "sq", "sr", "sv",
  "sw", "th", "tr", "uk", "vi", "zh-Hant", "zh",
];

// Locales awaiting translations for the receipt transaction picker options and linked rows.
const pickerPlaceholderLocales: readonly Locale[] = [
  "ar", "bn", "bs", "cs", "da", "de", "el", "es", "fa", "fi", "fil", "fr",
  "ga", "he", "hi", "hr", "hu", "hy", "id", "is", "it", "ja", "ko", "lt",
  "lv", "ms", "my-MM", "nl", "no", "pt", "ro", "ru", "sk", "sq", "sr", "sv",
  "sw", "th", "tr", "uk", "vi", "zh-Hant", "zh",
];

const alarmPlaceholderLocales: readonly Locale[] = pickerPlaceholderLocales;

// Exact key + value exceptions, never a blanket exemption for a language or an English word.
const identicalStrings: Partial<Record<MessageKey, IdenticalString>> = {
  "header.title": { value: "hestia", locales: "all" },
  "grants.domain.ioc": { value: "IOC", locales: "all" },
  "grants.domain.calendar": { value: "Calendar", locales: ["ro"] },
  "audit.result.ok": { value: "OK", locales: "all" },
  "rooms.iconNone": { value: "—", locales: "all" },
  "auto.id": { value: "id", locales: "all" },
  "rule.id": { value: "id", locales: "all" },
  "auto.trig.stateGlobal": { value: "{field} {op} {value}", locales: "all" },
  "auto.trig.cron": { value: "cron {expr}", locales: "all" },
  "rule.phWindowStart": { value: "HH:MM", locales: "all" },
  "rule.phWindowEnd": { value: "HH:MM", locales: "all" },

  // Reviewed native cognates and established UI loanwords; scoped to their actual locales.
  "role.admin": { value: "Admin", locales: ["da", "de", "fil", "fr", "hu", "id", "it", "ms", "sv", "tr"] },
  "role.operator": { value: "Operator", locales: ["bs", "de", "fil", "hr", "id", "ms", "nl", "pl", "ro", "sq"] },
  "login.username": { value: "Username", locales: ["fil"] },
  "login.password": { value: "Password", locales: ["fil", "it"] },
  "users.username": { value: "Username", locales: ["fil"] },
  "users.password": { value: "Password", locales: ["fil", "it"] },
  "users.role": { value: "Role", locales: ["cs"] },
  "audit.actor.system": { value: "System", locales: ["da", "de", "no", "pl", "sv"] },
  "audit.actor.automation": { value: "Automation: {id}", locales: ["fil"] },
  "audit.action.switch": { value: "Switch", locales: ["fil"] },
  "audit.action.ir": { value: "IR signal", locales: ["bs", "hr"] },
  "audit.action.scene": { value: "Scene", locales: ["da", "no"] },
  "audit.action.login": { value: "Login", locales: ["da", "pt"] },
  "audit.result.invalid": { value: "Invalid", locales: ["ro"] },
  "dbstats.title": { value: "Database", locales: ["da", "fil", "it", "nl", "no"] },
  "scene.badge": { value: "⏏ scene {id}", locales: ["da", "no"] },
  "ctl.sent": { value: "✓ sent", locales: ["is"] },
  "ctl.error": { value: "✗ error", locales: ["es", "fil"] },
  "ctl.mode": { value: "Mode", locales: ["fil", "fr", "id"] },
  "ctl.position": { value: "Position", locales: ["da", "de", "fr", "sv"] },
  "state.open": { value: "open", locales: ["nl"] },
  "klima.auto": { value: "Auto", locales: ["cs", "da", "de", "es", "fi", "fil", "fr", "hu", "it", "ms", "nl", "no", "pl", "pt", "ro", "sk", "sv"] },
  "klima.fan": { value: "Fan", locales: ["tr"] },
  "tbl.node": { value: "node", locales: ["da", "fil", "no"] },
  "tbl.actions": { value: "actions", locales: ["fr"] },
  "dev.channel": { value: "↳ channel {ep}", locales: ["fil"] },
  "type.blind": { value: "blind", locales: ["fil"] },
  "type.thermostat": { value: "thermostat", locales: ["fil", "fr"] },
  "type.plug": { value: "plug", locales: ["fil"] },
  "type.water": { value: "water", locales: ["nl"] },
  "mode.plain": { value: "mode: {mode}", locales: ["fil", "id"] },
  "auto.trigger": { value: "trigger", locales: ["fil", "it", "nl"] },
  "auto.conditions": { value: "conditions", locales: ["fr"] },
  "auto.actions": { value: "actions", locales: ["fr"] },
  "auto.edit": { value: "Edit", locales: ["id", "ms"] },
  "auto.error": { value: "error {status}", locales: ["es", "fil"] },
  "auto.trig.scene": { value: "scene {id} @node {node}", locales: ["da", "no"] },
  "auto.trig.state": { value: "node {node}{gang} {field} {op} {value}", locales: ["da", "fil", "no"] },
  "rule.error": { value: "error {status}", locales: ["es", "fil"] },
  "rule.trigger": { value: "trigger", locales: ["fil", "it", "nl"] },
  "rule.addCondition": { value: "+ condition", locales: ["fr"] },
  "rule.addAction": { value: "+ action", locales: ["fr"] },
  "rule.rcCondition": { value: "condition #{n}", locales: ["fr"] },
  "rule.phNode": { value: "node", locales: ["da", "fil", "no"] },
  "rule.file": { value: "file", locales: ["it"] },
  "rule.errGeneric": { value: "error", locales: ["es", "fil"] },



















  // budget.* values that are legitimately identical to English (symbols, formats, cognates).
  "budget.main.scopeWithState": { value: "{scope}: {state}", locales: ["pl", "it", "da", "de", "es", "pt", "nl", "sv", "no", "fi", "is", "cs", "sk", "hr", "bs", "sr", "lt", "lv", "hu", "uk", "ru", "ro", "el", "tr", "ar", "hi", "sq", "bn", "fa", "he", "ga", "id", "vi", "sw", "ms", "th", "ko", "fil", "my-MM"] },
  "budget.year.noData": { value: "—", locales: ["pl", "it", "da", "de", "fr", "es", "pt", "nl", "sv", "no", "fi", "is", "cs", "sk", "hr", "bs", "sr", "lt", "lv", "hu", "uk", "ru", "ro", "el", "tr", "ar", "hi", "sq", "bn", "fa", "hy", "he", "ga", "ja", "id", "vi", "sw", "ms", "th", "ko", "zh", "fil", "my-MM", "zh-Hant"] },
  "budget.export.xlsx": { value: "XLSX", locales: ["pl", "it", "da", "de", "fr", "es", "pt", "nl", "sv", "no", "fi", "is", "cs", "sk", "hr", "bs", "sr", "lt", "lv", "hu", "uk", "ru", "ro", "el", "tr", "ar", "hi", "sq", "bn", "fa", "hy", "he", "ga", "ja", "id", "vi", "sw", "ms", "th", "ko", "zh", "fil", "my-MM", "zh-Hant"] },
  "budget.export.csv": { value: "CSV", locales: ["pl", "it", "da", "de", "fr", "es", "pt", "nl", "sv", "no", "fi", "is", "cs", "sk", "hr", "bs", "sr", "lt", "lv", "hu", "uk", "ru", "ro", "el", "tr", "ar", "hi", "sq", "bn", "fa", "hy", "he", "ga", "ja", "id", "vi", "sw", "ms", "th", "ko", "zh", "fil", "my-MM", "zh-Hant"] },
  "budget.export.colStatus": { value: "Status", locales: ["pl", "da", "de", "pt", "nl", "sv", "no", "hr", "bs", "id", "ms"] },
  "budget.rules.conditionSummary": { value: "{field} {operator} “{value}”", locales: ["bn", "fil", "ga", "he", "hi", "id", "ko", "lv", "ms", "my-MM", "nl", "sq", "sw", "th", "tr", "vi", "zh", "pt"] },
  "budget.mortgages.windowRange": { value: "{start} – {end}", locales: ["pl", "it", "da", "de", "fr", "es", "pt", "nl", "sv", "no", "fi", "is", "cs", "sk", "hr", "bs", "sr", "lt", "lv", "hu", "uk", "ru", "ro", "el", "tr", "ar", "hi", "sq", "bn", "fa", "hy", "he", "ga", "ja", "id", "vi", "sw", "ms", "th", "ko", "zh", "fil", "my-MM", "zh-Hant"] },
  "budget.monthBudget.limitColumn": { value: "Limit", locales: ["pl", "de", "cs", "sk", "hr", "bs", "tr"] },
  "budget.monthBudget.noLimit": { value: "—", locales: ["pl", "it", "da", "de", "fr", "es", "pt", "nl", "sv", "no", "fi", "is", "cs", "sk", "hr", "bs", "sr", "lt", "lv", "hu", "uk", "ru", "ro", "el", "tr", "ar", "hi", "sq", "bn", "fa", "hy", "he", "ga", "ja", "id", "vi", "sw", "ms", "th", "ko", "zh", "fil", "my-MM", "zh-Hant"] },
  "budget.monthBudget.statusColumn": { value: "Status", locales: ["pl", "da", "de", "pt", "nl", "sv", "no", "hr", "bs", "id", "ms"] },
  "budget.monthBudget.noValue": { value: "—", locales: ["pl", "it", "da", "de", "fr", "es", "pt", "nl", "sv", "no", "fi", "is", "cs", "sk", "hr", "bs", "sr", "lt", "lv", "hu", "uk", "ru", "ro", "el", "tr", "ar", "hi", "sq", "bn", "fa", "hy", "he", "ga", "ja", "id", "vi", "sw", "ms", "th", "ko", "zh", "fil", "my-MM", "zh-Hant"] },
  "budget.main.title": { value: "Budget", locales: ["it", "da", "de", "fr", "nl", "sv"] },
  "budget.transactions.kind": { value: "Type", locales: ["da", "fr", "nl", "no"] },
  "budget.export.colType": { value: "Type", locales: ["da", "fr", "nl", "no"] },
  "budget.rules.kind": { value: "Type", locales: ["da", "fr", "nl", "no"] },
  "budget.rules.name": { value: "Name", locales: ["de"] },
  "budget.main.transactions": { value: "Transactions", locales: ["fr"] },
  "budget.transactions.title": { value: "Transactions", locales: ["fr"] },
  "budget.transactions.date": { value: "Date", locales: ["fr"] },
  "budget.export.sheet": { value: "Transactions", locales: ["fr"] },
  "budget.export.colDescription": { value: "Description", locales: ["fr"] },
  "budget.rules.fields.description": { value: "description", locales: ["fr"] },
  "budget.recurring.sources.description": { value: "Description", locales: ["fr"] },
  "budget.recurring.occurrences.zero": { value: "{n} occurrences", locales: ["fr"] },
  "budget.recurring.occurrences.one": { value: "{n} occurrence", locales: ["fr"] },
  "budget.recurring.occurrences.two": { value: "{n} occurrences", locales: ["fr"] },
  "budget.recurring.occurrences.few": { value: "{n} occurrences", locales: ["fr"] },
  "budget.recurring.occurrences.many": { value: "{n} occurrences", locales: ["fr"] },
  "budget.recurring.occurrences.other": { value: "{n} occurrences", locales: ["fr"] },
  "budget.quarantine.total": { value: "Total", locales: ["fr", "es", "pt", "ro"] },
  "budget.forecast.total": { value: "Total", locales: ["fr", "es", "pt", "ro"] },
  "budget.monthBudget.dateLabel": { value: "Date", locales: ["fr"] },
  "budget.monthBudget.totalLabel": { value: "Total", locales: ["fr", "es", "pt", "ro"] },
  "budget.overview.transferIn": { value: "in", locales: ["sv"] },
  "budget.overview.excludedIn": { value: "in", locales: ["sv"] },
  "budget.rules.value": { value: "text", locales: ["sv", "cs", "sk", "ro"] },
  "budget.rules.edit": { value: "Edit", locales: ["id", "ms"] },
  "budget.limits.edit": { value: "Edit", locales: ["id", "ms"] },
  "budget.mortgages.edit": { value: "Edit", locales: ["id", "ms"] },
  "budget.main.account": { value: "Account", locales: ["fil"] },
  "budget.main.kinds.savings": { value: "Savings", locales: ["fil"] },
  "budget.main.kinds.credit_card": { value: "Credit card", locales: ["fil"] },
  "budget.overview.account": { value: "Account", locales: ["fil"] },
  "budget.transfers.account": { value: "Account", locales: ["fil"] },
  "budget.transactions.kinds.refund": { value: "Refund", locales: ["fil"] },
  "budget.transactions.account": { value: "Account", locales: ["fil"] },
  "budget.export.accountFallback": { value: "Account", locales: ["fil"] },
  "budget.export.colAccount": { value: "Account", locales: ["fil"] },
  "budget.export.types.refund": { value: "refund", locales: ["fil"] },
  "budget.rules.kinds.refund": { value: "Refund", locales: ["fil"] },
  "budget.rules.account": { value: "Account", locales: ["fil"] },
  "budget.recurring.account": { value: "Account", locales: ["fil"] },
  "budget.quarantine.account": { value: "Account", locales: ["fil"] },
  "budget.forecast.account": { value: "Account", locales: ["fil"] },
  "budget.receipts.status": { value: "Status", locales: ["pl", "da", "de", "pt", "nl", "sv", "no", "hr", "bs", "id", "ms"] },
  "budget.receipts.date": { value: "Date", locales: ["fr"] },
  "budget.receipts.total": { value: "Total", locales: ["fr", "es", "pt", "ro"] },
  "budget.receipts.open": { value: "Details", locales: ["de", "nl"] },
  "budget.receipts.version": { value: "Version {version}", locales: ["da", "de", "fr", "sv"] },
  "budget.receipts.documentKind.invoice": { value: "Invoice", locales: ["fil"] },
  "budget.receipts.receiptKind.refund": { value: "Refund", locales: ["fil"] },
  "budget.receipts.paymentMethods.card": { value: "Card", locales: ["fil", "ro"] },
  "budget.receipts.paymentMethods.blik": { value: "BLIK", locales: "all" },
  "budget.receipts.paymentMethods.cash": { value: "Cash", locales: ["fil"] },
  "budget.receipts.lineKinds.item": { value: "Item", locales: ["fil", "id", "ms", "pt"] },
  "budget.receipts.nip": { value: "Tax ID (NIP)", locales: ["fil"] },
  "budget.receipts.linkedAccount": { value: "Account: {account}", locales: ["fil"] },
  "budget.receipts.merchantWithNip": { value: "{merchant} (NIP {nip})", locales: "all" },

  // Temporary English placeholders. Remove each locale as its translations land.
  "budget.overview.topCategories": { value: "Top 5 categories", locales: overviewPlaceholderLocales },
  "budget.overview.allCategoriesAndLimits": { value: "All categories and limits", locales: overviewPlaceholderLocales },
  "budget.overview.showAllCategories": { value: "Show all categories", locales: overviewPlaceholderLocales },
  "budget.uncategorised.summary.zero": { value: "{n} uncategorised transactions", locales: uncategorisedPlaceholderLocales },
  "budget.uncategorised.summary.one": { value: "{n} uncategorised transaction", locales: uncategorisedPlaceholderLocales },
  "budget.uncategorised.summary.two": { value: "{n} uncategorised transactions", locales: uncategorisedPlaceholderLocales },
  "budget.uncategorised.summary.few": { value: "{n} uncategorised transactions", locales: uncategorisedPlaceholderLocales },
  "budget.uncategorised.summary.many": { value: "{n} uncategorised transactions", locales: uncategorisedPlaceholderLocales },
  "budget.uncategorised.summary.other": { value: "{n} uncategorised transactions", locales: uncategorisedPlaceholderLocales },
  "budget.uncategorised.summaryLink": { value: "Organise", locales: uncategorisedPlaceholderLocales },
  "budget.uncategorised.organiseAll": { value: "Organise uncategorised transactions", locales: uncategorisedPlaceholderLocales },
  "budget.uncategorised.others": { value: "Other ({count})", locales: uncategorisedPlaceholderLocales },
  "budget.uncategorised.otherGroup": { value: "Other", locales: uncategorisedPlaceholderLocales },
  "budget.uncategorised.createRule": { value: "Create rule", locales: uncategorisedPlaceholderLocales },
  "budget.uncategorised.suggestion": { value: "Suggested category", locales: uncategorisedPlaceholderLocales },
  "budget.uncategorised.fromReceipt": { value: "Linked receipt", locales: uncategorisedPlaceholderLocales },
  "budget.uncategorised.fromHistory": { value: "Transaction history", locales: uncategorisedPlaceholderLocales },
  "budget.uncategorised.fromRule": { value: "Similar rule", locales: uncategorisedPlaceholderLocales },
  "budget.uncategorised.noSuggestion": { value: "No category suggested", locales: uncategorisedPlaceholderLocales },
  "budget.uncategorised.chooseCategory": { value: "Choose category…", locales: uncategorisedPlaceholderLocales },
  "budget.uncategorised.invalidNeedle": { value: "Enter text up to {limit} characters without line breaks or control characters.", locales: uncategorisedPlaceholderLocales },
  "budget.uncategorised.loadError": { value: "Uncategorised transactions could not be loaded.", locales: uncategorisedPlaceholderLocales },
  "budget.uncategorised.scope": { value: "Last 12 months", locales: uncategorisedPlaceholderLocales },
  "budget.uncategorised.empty": { value: "No uncategorised transactions in the last 12 months.", locales: uncategorisedPlaceholderLocales },
  "budget.uncategorised.unknownCounterparty": { value: "Unknown counterparty", locales: uncategorisedPlaceholderLocales },
  "budget.uncategorised.count": { value: "Entries: {count}", locales: uncategorisedPlaceholderLocales },

  "budget.receipts.transactionPickerDayDelta": { value: "{days} d", locales: "all" },
  "budget.receipts.transactionPickerPlnAmount": { value: "Amount in PLN", locales: pickerPlaceholderLocales },
  "budget.receipts.transactionPickerNbpEstimate": { value: "≈ {amount} at the NBP rate", locales: pickerPlaceholderLocales },
  "budget.receipts.transactionPickerSortDate": { value: "Closest date", locales: pickerPlaceholderLocales },
  "budget.receipts.transactionPickerSortAmount": { value: "Closest amount", locales: pickerPlaceholderLocales },
  "budget.receipts.transactionPickerIncludeLinked": { value: "Show linked transactions", locales: pickerPlaceholderLocales },
  "budget.receipts.transactionPickerGroupReservation": { value: "Reserved for a receipt group", locales: pickerPlaceholderLocales },
  "budget.receipts.transactionPickerTransferLeg": { value: "Part of a transfer", locales: pickerPlaceholderLocales },
  "budget.receipts.transactionPickerAttachEvidence": { value: "Attach as evidence to receipt", locales: pickerPlaceholderLocales },

  // Temporary English placeholders for the away-alarm UI until translations land.
  "grants.domain.alarm": { value: "Alarm", locales: alarmPlaceholderLocales },
  "audit.action.alarm_armed": { value: "Alarm armed", locales: alarmPlaceholderLocales },
  "audit.action.alarm_disarmed": { value: "Alarm disarmed", locales: alarmPlaceholderLocales },
  "audit.action.alarm_auto": { value: "Alarm auto mode", locales: alarmPlaceholderLocales },
  "audit.action.alarm_triggered": { value: "Alarm triggered", locales: alarmPlaceholderLocales },
  "audit.action.alarm_acked": { value: "Alarm acknowledged", locales: alarmPlaceholderLocales },
  "audit.action.alarm_pending": { value: "Alarm pending", locales: alarmPlaceholderLocales },
  "audit.action.alarm_cancelled": { value: "Alarm cancelled", locales: alarmPlaceholderLocales },
  "audit.action.alarm_settings": { value: "Alarm settings updated", locales: alarmPlaceholderLocales },
  "audit.action.alarm_effective": { value: "Alarm arming changed", locales: alarmPlaceholderLocales },
  "audit.result.armed": { value: "Armed", locales: alarmPlaceholderLocales },
  "audit.result.idle": { value: "Idle", locales: alarmPlaceholderLocales },
  "audit.result.pending": { value: "Pending", locales: alarmPlaceholderLocales },
  "audit.result.cancelled": { value: "Cancelled", locales: alarmPlaceholderLocales },
  "alarm.banner.title": { value: "Alarm — activity at home", locales: alarmPlaceholderLocales },
  "alarm.banner.pending": { value: "Alarm — entry delay", locales: alarmPlaceholderLocales },
  "alarm.banner.ack": { value: "Ack", locales: alarmPlaceholderLocales },
  "alarm.chip.home": { value: "Home", locales: alarmPlaceholderLocales },
  "alarm.chip.away": { value: "Away", locales: alarmPlaceholderLocales },
  "alarm.chip.unknown": { value: "Unknown", locales: alarmPlaceholderLocales },
  "alarm.chip.armed": { value: "Armed (manual)", locales: alarmPlaceholderLocales },
  "alarm.chip.disarmed": { value: "Disarmed (manual)", locales: alarmPlaceholderLocales },
  "alarm.member.home": { value: "{user}: home", locales: alarmPlaceholderLocales },
  "alarm.member.away": { value: "{user}: away", locales: alarmPlaceholderLocales },
  "alarm.member.unknown": { value: "{user}: unknown", locales: alarmPlaceholderLocales },
  "alarm.mode.label": { value: "Alarm mode", locales: alarmPlaceholderLocales },
  "alarm.mode.auto": { value: "Auto", locales: ["pl", ...alarmPlaceholderLocales] },
  "alarm.mode.armed": { value: "Armed", locales: alarmPlaceholderLocales },
  "alarm.mode.disarmed": { value: "Disarmed", locales: alarmPlaceholderLocales },
  "alarm.settings.title": { value: "Alarm", locales: alarmPlaceholderLocales },
  "alarm.settings.entryDelay": { value: "Entry delay (seconds)", locales: alarmPlaceholderLocales },
  "alarm.settings.quietStart": { value: "Quiet hours start", locales: alarmPlaceholderLocales },
  "alarm.settings.quietEnd": { value: "Quiet hours end", locales: alarmPlaceholderLocales },
  "alarm.settings.stale": { value: "Stale timeout (seconds)", locales: alarmPlaceholderLocales },
  "alarm.settings.sensors": { value: "Enabled sensors", locales: alarmPlaceholderLocales },
  "alarm.settings.save": { value: "Save", locales: alarmPlaceholderLocales },
  "alarm.settings.saved": { value: "✓ Saved", locales: alarmPlaceholderLocales },
  "alarm.settings.error": { value: "✗ Couldn’t save — try again", locales: alarmPlaceholderLocales },
  "alarm.settings.emptySensors": { value: "No door or motion sensors", locales: alarmPlaceholderLocales },
  "alarm.events.title": { value: "Alarm events", locales: alarmPlaceholderLocales },
  "alarm.events.empty": { value: "No alarm events yet", locales: alarmPlaceholderLocales },
  "alarm.events.loadMore": { value: "Load more", locales: alarmPlaceholderLocales },
  "alarm.events.ack": { value: "Ack", locales: alarmPlaceholderLocales },
  "alarm.events.state.pending": { value: "Pending", locales: alarmPlaceholderLocales },
  "alarm.events.state.fired": { value: "Fired", locales: alarmPlaceholderLocales },
  "alarm.events.state.cancelled": { value: "Cancelled", locales: alarmPlaceholderLocales },
  "alarm.events.kind.door": { value: "Door", locales: alarmPlaceholderLocales },
  "alarm.events.kind.motion": { value: "Motion", locales: alarmPlaceholderLocales },
  "alarm.events.ackedBy": { value: "Acked by {user}", locales: alarmPlaceholderLocales },
  "alarm.loadError": { value: "Could not load alarm status", locales: alarmPlaceholderLocales },
  "alarm.mode.error": { value: "Couldn’t change alarm mode — try again", locales: alarmPlaceholderLocales },
  "alarm.events.error": { value: "Couldn’t load alarm events — try again", locales: alarmPlaceholderLocales },
  "alarm.events.ackError": { value: "Couldn’t acknowledge — try again", locales: alarmPlaceholderLocales },
  "alarm.settings.loadError": { value: "Couldn’t load alarm settings — try again", locales: alarmPlaceholderLocales },
  "alarm.settings.retry": { value: "Retry", locales: alarmPlaceholderLocales },
};

function placeholders(message: string): string[] {
  // Compare sets, so translators may reorder or repeat a parameter. Include malformed/non-ASCII
  // names as well, so a translated token cannot silently escape the runtime's {\w+} interpolation.
  return [...new Set(message.match(/\{[^{}]*\}/g) ?? [])].sort();
}

describe("translation catalogs", () => {
  it("ships exactly one catalog for every supported locale", () => {
    expect(Object.keys(catalogs).sort()).toEqual(LOCALES.map((locale) => `./locales/${locale}.ts`).sort());
  });

  it("keeps identical-string exceptions explicit and current", () => {
    for (const [key, exception] of Object.entries(identicalStrings)) {
      expect(en[key as MessageKey], key).toBe(exception.value);
      const locales = exception.locales === "all" ? LOCALES.filter((locale) => locale !== "en") : exception.locales;
      expect(locales.length, key).toBeGreaterThan(0);
      for (const locale of locales) {
        expect(catalogs[`./locales/${locale}.ts`]?.[key], `${locale}: ${key}`).toBe(exception.value);
      }
    }
  });

  describe.each(LOCALES)("%s", (locale) => {
    const messages = catalogs[`./locales/${locale}.ts`] ?? {};
    const usesEnglishFallback = (key: string) =>
      locale !== "en" && locale !== "pl" && englishFallbackKeys.has(key) && !(key in messages);

    it("has every required source key and no extra keys", () => {
      expect(Object.keys(messages).sort()).toEqual(sourceKeys.filter((key) => !usesEnglishFallback(key)));
    });

    it("has non-empty messages with the source placeholder sets", () => {
      for (const [key, source] of Object.entries(en)) {
        if (usesEnglishFallback(key)) continue;
        const message = messages[key];
        expect(typeof message, key).toBe("string");
        expect(message?.trim(), key).not.toBe("");
        expect(placeholders(message ?? ""), key).toEqual(placeholders(source));
      }
    });

    it("provides each cardinal plural category required by Intl.PluralRules", () => {
      const categories = new Intl.PluralRules(locale).resolvedOptions().pluralCategories;
      for (const base of pluralBases) {
        for (const category of categories) {
          const key = `${base}.${category}`;
          expect(messages[key]?.trim(), key).toBeTruthy();
        }
      }
    });

    it("only shares explicitly reviewed strings with English", () => {
      if (locale === "en") return;
      const unreviewed = Object.entries(en).flatMap(([key, source]) => {
        if (messages[key] !== source) return [];
        const exception = identicalStrings[key as MessageKey];
        const allowed = exception?.value === source
          && (exception.locales === "all" || exception.locales.includes(locale));
        return allowed ? [] : [key];
      });
      expect(unreviewed).toEqual([]);
    });
  });
});
