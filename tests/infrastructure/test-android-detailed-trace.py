"""Controlled corruption/false-claim checks, independent of the Android writer."""

import copy
import importlib.util
import json
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location("trace_reader", Path(__file__).parents[2] /
                                            "scripts/read-android-detailed-trace.py")
reader = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reader)


class TraceReaderTests(unittest.TestCase):
    def setUp(self):
        self.identity = {"segment": "00112233-4455-6677-8899-aabbccddeeff",
                         "process": "11111111-1111-4111-8111-111111111111",
                         "version": 151, "origin": 1000}
        self.expected = [{"event": "Produced", "facts": {"first": 0, "reason": "None"}},
                         {"event": "FinalSequence", "facts": {"next": 1, "reason": "None"}}]
        self.rows = [dict(self.identity, kind="header", schema=1),
                     dict(self.expected[0], kind="event", ordinal=1, elapsed=0),
                     dict(self.expected[1], kind="event", ordinal=2, elapsed=20),
                     dict(kind="end", ordinal=3, lost=0, rejected=0, complete=True)]

    def read(self, rows=None, **kwargs):
        data = b"".join((json.dumps(row) + "\n").encode() for row in (rows or self.rows))
        return reader.read_trace(data, identity=kwargs.get("identity", self.identity),
                                 closed=kwargs.get("closed", True), expected=self.expected)

    def test_literal_positive_requires_operations_and_confirmed_closure(self):
        self.assertEqual(len(self.read()), 2)
        with self.assertRaises(ValueError):
            self.read(closed=False)

    def test_missing_duplicate_reordered_identity_loss_and_terminal_corruptions(self):
        variants = [self.rows[:2] + self.rows[3:], self.rows[:2] + self.rows[1:],
                    [self.rows[0], self.rows[2], self.rows[1], self.rows[3]], self.rows[:-1]]
        for key, value in (("lost", 1), ("rejected", 1), ("complete", False)):
            rows = copy.deepcopy(self.rows); rows[-1][key] = value; variants.append(rows)
        rows = copy.deepcopy(self.rows); rows[0]["version"] = 153; variants.append(rows)
        for rows in variants:
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.read(rows)

    def test_well_formed_false_final_or_consumption_claim_is_rejected(self):
        for event, facts in (("FinalSequence", {"next": 2, "reason": "None"}),
                             ("Consumed", {"next": 1, "reason": "None"})):
            rows = copy.deepcopy(self.rows); rows[2].update(event=event, facts=facts)
            with self.assertRaises(ValueError):
                self.read(rows)

    def test_private_unknown_and_invalid_scalar_fields_are_rejected(self):
        for key, value in (("token", "secret"), ("bytes", -1), ("time", float("nan")),
                           ("first", True), ("accepted", 1), ("reason", "arbitrary exception")):
            rows = copy.deepcopy(self.rows); rows[1]["facts"][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.read(rows)

    def test_duplicate_json_keys_are_rejected(self):
        with self.assertRaises(ValueError):
            reader.read_trace(b'{"kind":"header","kind":"end"}\n{}\n{}\n',
                              identity=self.identity, closed=True, expected=self.expected)

    def test_boolean_number_coercions_cannot_forge_schema_or_completion(self):
        for index, key, value in ((0, "schema", True), (-1, "complete", 1), (-1, "lost", False)):
            rows = copy.deepcopy(self.rows); rows[index][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.read(rows)


if __name__ == "__main__":
    unittest.main()
