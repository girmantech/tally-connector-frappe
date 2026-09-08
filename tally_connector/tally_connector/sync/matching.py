# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Match ERPNext parties/accounts to discovered Tally ledgers. No writes."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

from tally_connector.tally_connector.xml_reader import LedgerRecord


MAPPED = "Mapped"
UNMAPPED = "Unmapped"
AMBIGUOUS = "Ambiguous"

SOURCE_AUTO = "Auto Matched"
SOURCE_MANUAL = "Manual"


@dataclass(frozen=True)
class ErpRecord:
	doctype: str
	name: str
	display_name: str
	company: str = ""
	gstin: str = ""
	override_name: str = ""


@dataclass(frozen=True)
class MatchDecision:
	status: str
	tally_ledger_name: str = ""
	tally_masterid: str = ""
	tally_parent_group: str = ""
	mapping_source: str = ""
	candidates: tuple[str, ...] = field(default_factory=tuple)
	reason: str = ""


def normalize_name(value: str) -> str:
	text = unicodedata.normalize("NFKC", value or "")
	text = text.casefold().strip()
	text = re.sub(r"[\s._\-/]+", " ", text)
	text = re.sub(r"[^\w\s]", "", text, flags=re.UNICODE)
	return re.sub(r"\s+", " ", text).strip()


def normalize_gstin(value: str) -> str:
	return re.sub(r"\s+", "", (value or "")).upper()


def match_erp_record(erp: ErpRecord, ledgers: list[LedgerRecord] | tuple[LedgerRecord, ...]) -> MatchDecision:
	"""
	Map one ERPNext record to at most one Tally ledger.

	Signals (override, GSTIN, exact name, normalised name, alias) vote for ledger names.
	One ledger and no disagreement → Mapped. Two or more ledgers, or two signals naming
	different ledgers → Ambiguous. Never pick a winner among candidates.
	"""
	if not erp.doctype or not erp.name:
		return MatchDecision(status=UNMAPPED, reason="Missing ERPNext identity")

	override = (erp.override_name or "").strip()
	if override:
		hits = [row for row in ledgers if row.name == override]
		if len(hits) == 1:
			return _mapped(hits[0], SOURCE_MANUAL, "override tally_ledger_name")
		if not hits:
			return MatchDecision(
				status=UNMAPPED,
				reason=f"Override '{override}' is not in the Tally ledger mirror",
			)
		return MatchDecision(
			status=AMBIGUOUS,
			candidates=tuple(row.name for row in hits),
			reason="Override matched more than one mirror row",
		)

	votes: dict[str, list[str]] = {}

	gstin = normalize_gstin(erp.gstin)
	if gstin:
		gstin_hits = [row for row in ledgers if normalize_gstin(row.gstin) == gstin]
		_vote(votes, gstin_hits, "gstin")

	exact_names = {erp.display_name.strip(), erp.name.strip()} - {""}
	exact_hits = [row for row in ledgers if row.name in exact_names]
	_vote(votes, exact_hits, "exact name")

	norm_targets = {normalize_name(n) for n in exact_names if normalize_name(n)}
	# Alias-only hits are recorded separately below; keep normalised name votes on the ledger NAME.
	norm_name_hits = [row for row in ledgers if normalize_name(row.name) in norm_targets]
	_vote(votes, norm_name_hits, "normalised name")

	alias_hits = [
		row
		for row in ledgers
		if any(alias in exact_names or normalize_name(alias) in norm_targets for alias in row.aliases)
	]
	_vote(votes, alias_hits, "alias")

	if not votes:
		return MatchDecision(status=UNMAPPED, reason="No name, GSTIN, or alias match")

	if len(votes) > 1:
		return MatchDecision(
			status=AMBIGUOUS,
			candidates=tuple(sorted(votes)),
			reason="Signals pointed at different Tally ledgers: "
			+ "; ".join(f"{name} ({', '.join(reasons)})" for name, reasons in sorted(votes.items())),
		)

	ledger_name = next(iter(votes))
	row = next((item for item in ledgers if item.name == ledger_name), None)
	if row is None:
		return MatchDecision(status=UNMAPPED, reason="Matched name missing from mirror")
	reason = ", ".join(votes[ledger_name])
	return _mapped(row, SOURCE_AUTO, reason)


def _vote(votes: dict[str, list[str]], hits: list[LedgerRecord], reason: str) -> None:
	# One signal hitting several ledgers is Ambiguous even before other signals vote.
	names = list(dict.fromkeys(row.name for row in hits))
	if len(names) > 1:
		for name in names:
			votes.setdefault(name, [])
			if reason not in votes[name]:
				votes[name].append(reason)
		return
	if len(names) == 1:
		votes.setdefault(names[0], [])
		if reason not in votes[names[0]]:
			votes[names[0]].append(reason)


def _mapped(row: LedgerRecord, source: str, reason: str) -> MatchDecision:
	return MatchDecision(
		status=MAPPED,
		tally_ledger_name=row.name,
		tally_masterid=row.masterid,
		tally_parent_group=row.parent,
		mapping_source=source,
		reason=reason,
	)
