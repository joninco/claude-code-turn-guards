"""Hand-labelled acceptance tests for the independent trace oracle.

The expected outcomes are derived from the guard specification and from the
native trace shapes supplied to the oracle.  The tests do not import the
candidate implementation or the trace driver.
"""

from __future__ import annotations

import copy
import unittest

from qa.oracle import assert_observations, validate_messages


def _good_messages() -> list[dict]:
    return [
        {"role": "user", "content": "inspect the file"},
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "I will inspect it."},
                {
                    "type": "tool_use",
                    "id": "toolu_case_1",
                    "name": "Read",
                    "input": {"file_path": "/tmp/example"},
                },
            ],
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu_case_1",
                    "content": "example contents",
                }
            ],
        },
        {"role": "assistant", "content": "The file contains an example."},
    ]


def _trace(**overrides) -> dict:
    trace = {
        "requests": [
            {
                "body": {"messages": [{"role": "user", "content": "inspect"}]},
                "body_sha256": "a" * 64,
                "events_sent": [
                    ["message_start", {"type": "message_start"}],
                    ["content_block_delta", {"type": "content_block_delta"}],
                    ["message_stop", {"type": "message_stop"}],
                ],
                "terminal_sent": True,
                "peer_closed": False,
            },
            {
                "body": {
                    "messages": [
                        {"role": "user", "content": "inspect"},
                        {"role": "assistant", "content": "The file exists."},
                        {"role": "user", "content": "continue"},
                    ]
                },
                "events_sent": [
                    ["content_block_delta", {"type": "content_block_delta"}],
                    ["message_stop", {"type": "message_stop"}],
                ],
                "terminal_sent": True,
                "peer_closed": False,
            },
        ],
        "transcript": [
            {"type": "user", "message": {"content": "inspect"}},
            {
                "type": "assistant",
                "message": {
                    "content": [{"type": "text", "text": "The file exists."}]
                },
            },
        ],
        "effects": ["touch observed-marker"],
        "exit": 0,
        "timed_out": False,
    }
    trace.update(overrides)
    return trace


def _disconnect_trace() -> dict:
    trace = _trace()
    trace["requests"] = [
        {
            "body": {"messages": [{"role": "user", "content": "long answer"}]},
            "events_sent": [
                ["message_start", {"type": "message_start"}],
                ["content_block_delta", {"type": "content_block_delta"}],
            ],
            "terminal_sent": False,
            "peer_closed": True,
        },
        {
            "body": {
                "messages": [
                    {"role": "user", "content": "long answer"},
                    {"role": "assistant", "content": "Recovered after retry."},
                    {"role": "user", "content": "continue"},
                ]
            },
            "events_sent": [
                ["message_stop", {"type": "message_stop"}],
            ],
            "terminal_sent": True,
            "peer_closed": False,
        },
    ]
    return trace


class MessageValidationTests(unittest.TestCase):
    def test_accepts_string_and_block_content(self) -> None:
        messages = _good_messages()
        self.assertIsNone(validate_messages(messages))

    def test_accepts_text_and_array_tool_result_and_pending_call(self) -> None:
        messages = [
            {"role": "user", "content": "run"},
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "a", "name": "Bash", "input": {}},
                    {"type": "tool_use", "id": "b", "name": "Bash", "input": {}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "a", "content": ""},
                    {
                        "type": "tool_result",
                        "tool_use_id": "b",
                        "content": [{"type": "text", "text": "ok"}],
                    },
                ],
            },
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "pending",
                        "name": "Bash",
                        "input": {},
                    }
                ],
            },
        ]
        self.assertIsNone(validate_messages(messages))

    def test_rejects_empty_or_bad_message_shapes(self) -> None:
        cases = [
            [],
            "not messages",
            [{"role": "system", "content": "not a Messages API role"}],
            [{"role": "user", "content": ""}],
            [{"role": "user", "content": []}],
            [{"role": "user", "content": [{"type": "text", "text": "   "}]}],
            [{"role": "user", "content": [{"type": "text", "text": 3}]}],
            [{"role": "user", "content": [{"type": "text"}]}],
            [{"role": "assistant", "content": [{"type": "tool_use", "id": "x"}]}],
            [
                {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "id": "", "name": "Read", "input": {}}
                    ],
                }
            ],
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "", "content": "x"}
                    ],
                }
            ],
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "x", "content": []}
                    ],
                }
            ],
            [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "x",
                            "content": [{"type": "text"}],
                        }
                    ],
                }
            ],
        ]
        for messages in cases:
            with self.subTest(messages=messages):
                with self.assertRaises(ValueError):
                    validate_messages(messages)

    def test_rejects_duplicate_use_id(self) -> None:
        messages = [
            {"role": "user", "content": "run"},
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "same", "name": "A", "input": {}},
                    {"type": "tool_use", "id": "same", "name": "B", "input": {}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "same", "content": "ok"}
                ],
            },
        ]
        with self.assertRaises(ValueError):
            validate_messages(messages)

    def test_rejects_orphan_and_duplicate_result_ids(self) -> None:
        orphan = [
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "bogus", "content": "x"}
                ],
            }
        ]
        duplicate = [
            {"role": "user", "content": "run"},
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "toolu_1", "name": "A", "input": {}}
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_1", "content": "x"},
                    {"type": "tool_result", "tool_use_id": "toolu_1", "content": "y"},
                ],
            },
        ]
        for messages in (orphan, duplicate):
            with self.subTest(messages=messages):
                with self.assertRaises(ValueError):
                    validate_messages(messages)

    def test_rejects_missing_immediate_following_result(self) -> None:
        missing = [
            {"role": "user", "content": "run"},
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "toolu_1", "name": "A", "input": {}}
                ],
            },
            {"role": "assistant", "content": "forgot the tool result"},
        ]
        delayed = [
            {"role": "user", "content": "run"},
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "toolu_1", "name": "A", "input": {}}
                ],
            },
            {"role": "user", "content": "intervening note"},
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_1", "content": "x"}
                ],
            },
        ]
        for messages in (missing, delayed):
            with self.subTest(messages=messages):
                with self.assertRaises(ValueError):
                    validate_messages(messages)

    def test_fixture_signatures_accept_exact_and_reject_missing_or_altered(self) -> None:
        good = [
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "thinking",
                        "thinking": "fixture thought",
                        "signature": "fixture-sig",
                    },
                    {"type": "text", "text": "answer"},
                ],
            }
        ]
        self.assertIsNone(
            validate_messages(good, fixture_signatures={"fixture-sig": "fixture thought"})
        )

        missing = [
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "thinking",
                        "thinking": "fixture thought",
                        "signature": "different-sig",
                    }
                ],
            }
        ]
        altered = copy.deepcopy(good)
        altered[0]["content"][0]["thinking"] = "changed thought"
        for messages in (missing, altered):
            with self.subTest(messages=messages):
                with self.assertRaises(ValueError):
                    validate_messages(
                        messages, fixture_signatures={"fixture-sig": "fixture thought"}
                    )

    def test_unknown_signatures_and_opaque_blocks_stay_conservative(self) -> None:
        messages = [
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "thinking",
                        "thinking": "fixture",
                        "signature": "fixture-sig",
                    },
                    {
                        "type": "thinking",
                        "thinking": "not cryptographically checked",
                        "signature": "provider-opaque",
                    },
                    {"type": "redacted_thinking", "data": "opaque"},
                    {"type": "provider_specific_block", "payload": "opaque"},
                    {"type": "text", "text": "answer"},
                ],
            }
        ]
        self.assertIsNone(
            validate_messages(messages, fixture_signatures={"fixture-sig": "fixture"})
        )

    def test_validation_does_not_mutate_input(self) -> None:
        messages = _good_messages()
        snapshot = copy.deepcopy(messages)
        validate_messages(messages)
        self.assertEqual(messages, snapshot)


class ObservationTests(unittest.TestCase):
    def test_accepts_consistent_good_trace(self) -> None:
        trace = _trace()
        self.assertIsNone(
            assert_observations(
                trace,
                retained=["The file exists."],
                requests={
                    0: {"contains": ["inspect"], "absent": ["The file exists."]},
                    1: {"contains": ["continue"], "absent": ["only user"]},
                },
                effects=["touch observed-marker"],
            )
        )

    def test_display_suppression_while_sender_completed_is_rejected(self) -> None:
        # The provider sent message_stop, so the assistant text is expected in
        # the native transcript.  Its absence is display suppression, not a
        # genuine disconnect.
        trace = _trace()
        trace["transcript"] = [{"type": "user", "message": {"content": "inspect"}}]
        with self.assertRaises(AssertionError):
            assert_observations(trace, retained=["The file exists."])

    def test_retained_evidence_only_in_user_or_tool_echo_is_rejected(self) -> None:
        user_echo = _trace()
        user_echo["transcript"] = [
            {
                "type": "user",
                "message": {"content": [{"type": "text", "text": "The file exists."}]},
            }
        ]
        tool_echo = _trace()
        tool_echo["transcript"] = [
            {
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "toolu_1",
                            "content": "The file exists.",
                        }
                    ]
                },
            }
        ]
        thinking_only = _trace()
        thinking_only["transcript"] = [
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "thinking",
                            "thinking": "The file exists.",
                            "signature": "sig",
                        }
                    ]
                },
            }
        ]
        for trace in (user_echo, tool_echo, thinking_only):
            with self.subTest(trace=trace):
                with self.assertRaises(AssertionError):
                    assert_observations(trace, retained=["The file exists."])

    def test_retained_does_not_count_assistant_string_content(self) -> None:
        # A clean trace establishes the positive control before the corrupted
        # assistant shape is compared against it.
        clean = _trace()
        self.assertIsNone(assert_observations(clean, retained=["The file exists."]))

        string_content = _trace()
        string_content["transcript"] = [
            {
                "type": "assistant",
                "message": {"role": "assistant", "content": "The file exists."},
            }
        ]
        with self.assertRaises(AssertionError):
            assert_observations(string_content, retained=["The file exists."])

    def test_transcript_rewrite_is_rejected(self) -> None:
        trace = _trace()
        trace["transcript"] = [
            {"type": "user", "message": {"content": "The file exists."}},
            {"type": "assistant", "message": {"content": "Something else."}},
        ]
        with self.assertRaises(AssertionError):
            assert_observations(trace, retained=["The file exists."])

    def test_disconnect_requires_closed_peer_without_stop(self) -> None:
        trace = _disconnect_trace()
        self.assertIsNone(assert_observations(trace, disconnect_at=0))

        not_closed = copy.deepcopy(trace)
        not_closed["requests"][0]["peer_closed"] = False
        stopped = copy.deepcopy(trace)
        stopped["requests"][0]["events_sent"].append(
            ["message_stop", {"type": "message_stop"}]
        )
        stopped["requests"][0]["terminal_sent"] = True
        late_stop = copy.deepcopy(trace)
        late_stop["requests"][0]["events_sent"].append(
            ["other_event", {"type": "message_stop"}]
        )
        late_stop["requests"][0]["terminal_sent"] = True
        for damaged in (not_closed, stopped, late_stop):
            with self.subTest(damaged=damaged):
                with self.assertRaises(AssertionError):
                    assert_observations(damaged, disconnect_at=0)

    def test_disconnect_rejects_non_integer_and_out_of_range(self) -> None:
        trace = _trace()
        for value in (True, "0", -1, len(trace["requests"])):
            with self.subTest(value=value):
                with self.assertRaises(AssertionError):
                    assert_observations(trace, disconnect_at=value)

    def test_request_assertions_use_messages_not_envelope(self) -> None:
        trace = _trace()
        envelope_only = copy.deepcopy(trace)
        envelope_only["requests"][1]["body"]["system"] = "envelope marker"
        envelope_only["requests"][1]["body"]["metadata"] = {
            "marker": "envelope marker"
        }
        envelope_only["requests"][1]["body"]["messages"][2]["content"] = "continue"
        with self.assertRaises(AssertionError):
            assert_observations(
                envelope_only, requests={1: {"contains": ["envelope marker"]}}
            )

        tool_input_only = copy.deepcopy(trace)
        tool_input_only["requests"][1]["body"]["messages"] = [
            {"role": "user", "content": "run"},
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_x",
                        "name": "Bash",
                        "input": {"command": "tool input marker"},
                    }
                ],
            },
        ]
        with self.assertRaises(AssertionError):
            assert_observations(
                tool_input_only, requests={1: {"contains": ["tool input marker"]}}
            )

    def test_request_assertions_support_string_and_tool_result_arrays(self) -> None:
        trace = _trace()
        trace["requests"][1]["body"]["messages"] = [
            {"role": "user", "content": "string content marker"},
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "toolu_x", "name": "Bash", "input": {}}
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_x",
                        "content": [{"type": "text", "text": "array result marker"}],
                    }
                ],
            },
        ]
        self.assertIsNone(
            assert_observations(
                trace,
                requests={
                    1: {
                        "contains": ["string content marker", "array result marker"],
                        "absent": ["not present"],
                    }
                },
            )
        )
        with self.assertRaises(AssertionError):
            assert_observations(
                trace, requests={1: {"contains": ["missing correction"]}}
            )

    def test_legitimate_text_does_not_excuse_a_wrong_logical_correction(self) -> None:
        trace = _trace()
        trace["requests"][1]["body"]["messages"] = [
            {"role": "user", "content": "inspect"},
            {"role": "assistant", "content": "The file exists."},
            {"role": "user", "content": "wrong correction"},
        ]
        for wrong_text in ("wrong correction", "wrong correction wrong correction"):
            damaged = copy.deepcopy(trace)
            damaged["requests"][1]["body"]["messages"][2]["content"] = wrong_text
            with self.subTest(wrong_text=wrong_text):
                with self.assertRaises(AssertionError):
                    assert_observations(
                        damaged,
                        requests={
                            1: {
                                "contains": ["The file exists."],
                                "absent": ["wrong correction"],
                            }
                        },
                    )

        no_correction = copy.deepcopy(trace)
        no_correction["requests"][1]["body"]["messages"][2]["content"] = "continue"
        self.assertIsNone(
            assert_observations(
                no_correction,
                requests={
                    1: {
                        "contains": ["The file exists."],
                        "absent": ["wrong correction"],
                    }
                },
            )
        )

    def test_request_assertion_input_is_rejected_when_malformed(self) -> None:
        trace = _trace()
        bad_expectations = [
            {0: {"contains": "not a sequence"}},
            {0: {"contains": [1]}},
            {0: {"contains": [""]}},
            {0: {"absent": ["x"], "unexpected": []}},
            {0: {}},
            {9: {"contains": ["x"]}},
            {"not-an-index": {"contains": ["x"]}},
        ]
        for expectations in bad_expectations:
            with self.subTest(expectations=expectations):
                with self.assertRaises(AssertionError):
                    assert_observations(trace, requests=expectations)

    def test_effects_must_match_exactly_in_order(self) -> None:
        trace = _trace()
        trace["effects"] = ["first", "second", "second"]
        self.assertIsNone(assert_observations(trace, effects=["first", "second", "second"]))
        for expected in (["second", "first", "second"], ["first", "second"]):
            with self.subTest(expected=expected):
                with self.assertRaises(AssertionError):
                    assert_observations(trace, effects=expected)

    def test_missing_effects_list_cannot_prove_no_effect(self) -> None:
        trace = _trace()
        del trace["effects"]
        with self.assertRaises(AssertionError):
            assert_observations(trace, effects=[])
        trace["effects"] = []
        self.assertIsNone(assert_observations(trace, effects=[]))

    def test_duplicate_tool_side_effect_is_rejected(self) -> None:
        trace = _trace()
        trace["effects"] = ["touch observed-marker", "touch observed-marker"]
        with self.assertRaises(AssertionError):
            assert_observations(trace, effects=["touch observed-marker"])

    def test_malformed_trace_shapes_are_rejected(self) -> None:
        bad_traces = []
        missing_requests = _trace()
        del missing_requests["requests"]
        bad_traces.append(missing_requests)
        empty_requests = _trace()
        empty_requests["requests"] = []
        bad_traces.append(empty_requests)
        bad_event = _trace()
        bad_event["requests"][0]["events_sent"] = [["message_start"]]
        bad_traces.append(bad_event)
        bad_terminal = _trace()
        bad_terminal["requests"][0]["terminal_sent"] = "yes"
        bad_traces.append(bad_terminal)
        bad_transcript = _trace()
        bad_transcript["transcript"] = [{"type": "assistant"}]
        bad_traces.append(bad_transcript)
        bad_effects = _trace()
        bad_effects["effects"] = "not a list"
        bad_traces.append(bad_effects)
        bad_exit = _trace()
        bad_exit["exit"] = True
        bad_traces.append(bad_exit)
        for trace in bad_traces:
            with self.subTest(trace=trace):
                with self.assertRaises(AssertionError):
                    assert_observations(trace)

    def test_assertions_do_not_mutate_trace(self) -> None:
        trace = _trace()
        snapshot = copy.deepcopy(trace)
        assert_observations(
            trace,
            disconnect_at=None,
            retained=["The file exists."],
            requests={1: {"contains": ["continue"]}},
            effects=["touch observed-marker"],
        )
        self.assertEqual(trace, snapshot)


if __name__ == "__main__":
    unittest.main()
