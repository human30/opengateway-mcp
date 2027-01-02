"""opengateway_chat: stand-ins for a blocked model, web search, text files and prices.

The hosted Worker is a second program that has to behave the same, so it runs the same tests.
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
import unittest

from fake_gateway import ECO, HAIKU, KEY, LUNA, MODELS, error, hang_up, png
from stdio_client import ROOT, Client
from test_server import ServerCase

CHAT = "opengateway_chat"
SOL = "openai/gpt-6-sol"


class ChatCase(ServerCase):
    def ask(self, prompt="hi", **arguments):
        """The answer's text and its details."""
        result = self.client.call(CHAT, dict(arguments, prompt=prompt))
        self.assertFalse(result["isError"], result)
        return result["content"][0]["text"], json.loads(result["content"][1]["text"])

    def details(self, prompt="hi", **arguments):
        return self.ask(prompt, **arguments)[1]

    def fails(self, prompt="hi", **arguments):
        return self.client.refused(CHAT, dict(arguments, prompt=prompt))

    def sent(self, path, number=-1):
        return json.loads(self.gateway.posts(path)[number][3])

    def lines(self, path="/chat/completions"):
        """Who was asked, in which order, request by request."""
        bodies = [json.loads(request[3]) for request in self.gateway.posts(path)]
        return [[b["model"], *(b.get("extra") or {}).get("fallbacks", [])] for b in bodies]

    def paid(self):
        return [request[1] for request in self.gateway.requests if request[0] == "POST"]


class SameOnBothServers:
    def test_an_ordinary_answer(self):
        said, details = self.ask("안녕 😀", system="Be brief", reasoning_effort="low")
        self.assertEqual(said, "You said: 안녕 😀")
        self.assertEqual((details["model"], details["cost_usd"]), (ECO, 0.0001))
        self.assertNotIn("instead_of", details)
        self.assertNotIn("note", details)
        body = self.sent("/chat/completions")
        self.assertEqual((body["model"], body["extra"]), (ECO, {"fallbacks": [LUNA, HAIKU]}))
        self.assertEqual(body["messages"][0], {"role": "system", "content": "Be brief"})
        self.assertEqual(body["reasoning_effort"], "low")

    def test_a_model_that_only_has_responses(self):
        said, details = self.ask(model=SOL, max_output_tokens=50)
        self.assertEqual((said, details["model"]), ("Hello from responses", SOL))
        self.assertEqual(details["estimated_cost_usd"], 0.000044)
        self.assertEqual(self.sent("/responses")["max_output_tokens"], 50)
        self.assertEqual(self.gateway.posts("/chat/completions"), [])

    # -- stand-ins --

    def test_the_next_model_answers_and_is_named(self):
        self.gateway.blocked[ECO] = (429, "")
        details = self.details()
        self.assertEqual((details["model"], details["instead_of"]), (LUNA, ECO))
        self.assertIn(f"{ECO} could not answer, so {LUNA} did, at $0.1 in, $0.5", details["note"])
        self.assertIn("instead of $0.03 in, $0.12 out", details["note"])
        self.assertEqual(self.lines(), [[ECO, LUNA, HAIKU]])
        self.gateway.blocked[LUNA] = (503, "service_unavailable")
        self.assertEqual(self.details("again")["model"], HAIKU)

    def test_a_name_without_maker_or_with_a_date_is_understood(self):
        names = (("gpt-6-luna-2026-10-01", LUNA), ("deepseek-v4.1-flash-eco", ECO), ("else", "else"))
        for said, model in names:
            events = [{"model": said, "choices": [{"delta": {}, "finish_reason": "stop"}]}]
            self.gateway.next("/chat/completions", lambda http, _, e=events: http.stream(e))
            details = self.details(said)
            self.assertEqual(details["model"], model)
            self.assertEqual(details.get("instead_of"), ECO if model == LUNA else None)

    def test_all_blocked(self):
        self.gateway.blocked = {ECO: (429, ""), LUNA: (429, ""), HAIKU: (402, "")}
        self.assertIn("HTTP 402", self.fails())
        self.assertEqual(len(self.lines()), 1)

    def test_switched_off_or_chosen(self):
        self.gateway.blocked[ECO] = (429, "")
        self.assertIn("HTTP 429", self.fails(fallbacks=[]))
        self.assertIn("HTTP 429", self.fails(fallbacks=["none"]))
        self.assertEqual(self.lines(), [[ECO], [ECO]])
        self.assertEqual(self.details(fallbacks=[HAIKU, LUNA])["model"], HAIKU)
        self.assertEqual(self.lines()[-1], [ECO, HAIKU, LUNA])
        self.details(model=LUNA)
        self.assertEqual(self.lines()[-1], [LUNA, HAIKU])

    def test_a_chosen_stand_in_that_cannot_help_is_an_error(self):
        for model in ("openai/gpt-6-lunar", SOL, "old/retired"):
            self.assertIn(f"{model} can't stand in", self.fails(fallbacks=[model]))
        self.assertEqual(self.lines(), [])

    def test_refusals_before_the_start_go_on_by_themselves(self):
        refusals = (error(401, "model_access_denied"), error(400, "model_not_found"))
        for number, refusal in enumerate(refusals):
            self.gateway.next("/chat/completions", refusal)
            details = self.details(f"hi {number}")
            self.assertEqual((details["model"], details["instead_of"]), (LUNA, ECO))
            self.assertEqual(self.lines()[-2:], [[ECO, LUNA, HAIKU], [LUNA, HAIKU]])
        busy = error(429, "concurrency_limit_exceeded")
        self.gateway.next("/chat/completions", busy, busy, busy)
        self.assertEqual(self.details()["model"], LUNA)
        self.assertEqual(len(self.lines()), 8)  # A busy model is asked three times first.

    def test_what_must_not_move_on(self):
        said = self.fails(model="openai/gpt-6-lunar")
        self.assertIn("Copy an exact ID", said)
        self.assertIn(f"Close to it: {LUNA}", said)
        self.gateway.next("/chat/completions", error(400, "content_filter", "Blocked content"))
        self.assertIn("Blocked content", self.fails())
        for number, trouble in enumerate((error(500, ""), error(429, ""), hang_up)):
            self.gateway.next("/chat/completions", trouble)
            self.assertIn("may already have been billed", self.fails(f"ho {number}"))
        self.assertEqual(len(self.lines()), 5)

    def test_a_broken_answer_is_no_success(self):
        chunk = {"id": "gen-7", "choices": [{"delta": {"content": "half an ans"}}]}
        done = {"choices": [{"finish_reason": "stop", "delta": {"content": "half"}}]}
        failed = {"error": {"message": "the model fell over"}}
        for number, (events, words) in enumerate(
            (([chunk], "gen-7"), ([done, failed], "fell over"), ([], "ended early"))
        ):
            rule = lambda http, _, e=events: http.stream(e, done=False)  # noqa: E731
            self.gateway.next("/chat/completions", rule)
            said = self.fails(str(number))
            self.assertIn("broke off", said)
            self.assertIn("may already have been billed", said)
            self.assertIn(words, said)
        self.assertEqual(len(self.lines()), 3)

    # -- several models at once --

    def test_answers_of_several_models_come_under_each_other(self):
        self.gateway.blocked[LUNA] = (503, "service_unavailable")
        said, details = self.ask(models=[ECO, LUNA, SOL])
        self.assertIn(f"## {ECO}\n\nYou said: hi\n\n## {LUNA}\n\n(No answer. ", said)
        self.assertTrue(said.endswith(f"## {SOL}\n\nHello from responses"), said)
        eco, luna, sol = details["answers"]
        self.assertEqual((eco["model"], eco["cost_usd"]), (ECO, 0.0001))
        self.assertEqual(luna["model"], LUNA)
        self.assertIn("may already have been billed", luna["error"])
        self.assertEqual((sol["model"], sol["estimated_cost_usd"]), (SOL, 0.000044))
        # Luna may have been billed, so this is no total.
        self.assertTrue(luna["maybe_billed"])
        self.assertFalse(details["cost_complete"])
        self.assertEqual([row["model"] for row in details["unknown_costs"]], [LUNA])
        self.assertIn("real total may be higher", details["note"])
        self.assertEqual(details["estimated_known_subtotal_cost_usd"], 0.000144)
        self.assertNotIn("estimated_total_cost_usd", details)
        # Nobody stands in, or two of the answers could come from the same model.
        self.assertEqual(sorted(self.lines()), [[ECO], [LUNA]])
        self.assertEqual(self.lines("/responses"), [[SOL]])

    def test_several_models_are_asked_at_the_same_time(self):
        both = threading.Barrier(2, timeout=15)

        def rule(http, body):
            both.wait()
            self.gateway.answer(http, "/chat/completions", body)

        self.gateway.next("/chat/completions", rule, rule)
        details = self.details(models=[ECO, HAIKU])
        self.assertEqual((details["total_cost_usd"], details["cost_complete"]), (0.0002, True))
        self.assertNotIn("note", details)

    def test_a_refused_model_costs_nothing_so_the_total_is_complete(self):
        self.gateway.blocked[LUNA] = (402, "")
        details = self.details(models=[ECO, LUNA])
        self.assertFalse(details["answers"][1]["maybe_billed"])
        self.assertEqual((details["total_cost_usd"], details["cost_complete"]), (0.0001, True))

    def test_an_unknown_price_is_not_counted_as_nothing(self):
        models = [dict(m, pricing={}) if m["id"] == LUNA else m for m in MODELS]
        self.gateway.next("/models", lambda http, _: http.send(200, {"data": models}))

        def without_cost(http, body):
            usage = {"prompt_tokens": 3, "completion_tokens": 5}
            choice = {"delta": {"content": "hi"}, "finish_reason": "stop"}
            http.stream([{"model": json.loads(body)["model"], "choices": [choice], "usage": usage}])

        self.gateway.next("/chat/completions", *[without_cost] * 4)
        details = self.details(models=[ECO, LUNA])
        self.assertEqual(details["estimated_known_subtotal_cost_usd"], 0.00000069)
        unknown = [{"model": LUNA, "reason": "the price isn't known here"}]
        self.assertEqual((details["cost_complete"], details["unknown_costs"]), (False, unknown))

        arguments = {"prompt": "hi", "models": [ECO, LUNA], "estimate_only": True}
        shown = self.client.said(CHAT, arguments)
        self.assertEqual(shown["unpriced_models"], [LUNA])
        self.assertIn(f"Not every price of {LUNA} is known", shown["note"])
        self.assertIn("known_subtotal_estimated_input_cost_usd", shown)
        self.assertNotIn("total_estimated_input_cost_usd", shown)

    def prices(self, **pricing):
        """A catalog with these prices for Luna, and answers that don't name their cost."""
        models = [dict(m, pricing=pricing) if m["id"] == LUNA else m for m in MODELS]
        self.gateway.next("/models", lambda http, _: http.send(200, {"data": models}))

        def rule(http, body):
            usage = {"prompt_tokens": 3, "completion_tokens": 5}
            choice = {"delta": {"content": "hi"}, "finish_reason": "stop"}
            http.stream([{"model": json.loads(body)["model"], "choices": [choice], "usage": usage}])

        self.gateway.next("/chat/completions", *[rule] * 4)

    def test_a_missing_output_price_is_not_free(self):
        self.prices(prompt="0.002", completion=None)
        luna = self.details(model=LUNA, fallbacks=[])
        self.assertEqual(luna["estimated_known_subtotal_cost_usd"], 0.006)
        self.assertEqual(luna["unpriced"], ["output tokens"])
        self.assertNotIn("estimated_cost_usd", luna)
        self.assertIn("leaves out the output tokens", luna["note"])
        details = self.details(models=[ECO, LUNA])
        self.assertFalse(details["cost_complete"])
        self.assertEqual(details["estimated_known_subtotal_cost_usd"], 0.00600069)
        reason = "the price of its output tokens isn't known here"
        self.assertEqual(details["unknown_costs"], [{"model": LUNA, "reason": reason}])
        self.assertNotIn("estimated_total_cost_usd", details)

        arguments = {"prompt": "hi", "models": [ECO, LUNA], "estimate_only": True}
        shown = self.client.said(CHAT, arguments)
        self.assertIn("$2000.00 in, unknown out", shown["models"][1]["price"])
        self.assertIn("total_estimated_input_cost_usd", shown)  # All of the input has a price.
        shown = self.client.said(CHAT, dict(arguments, max_output_tokens=10))
        self.assertEqual(shown["models"][1]["unpriced"], ["output tokens"])
        self.assertEqual(shown["unpriced_models"], [LUNA])
        self.assertIn("total_estimated_input_cost_usd", shown)
        self.assertIn("known_subtotal_estimated_cost_at_full_length_usd", shown)
        self.assertNotIn("total_estimated_cost_at_full_length_usd", shown)

    def test_a_missing_input_price_is_not_free(self):
        self.prices(completion="0.002")
        details = self.details(models=[ECO, LUNA])
        self.assertEqual(details["answers"][1]["unpriced"], ["input tokens"])
        self.assertEqual(details["estimated_known_subtotal_cost_usd"], 0.01000069)
        self.assertFalse(details["cost_complete"])

    def test_a_price_of_zero_is_known(self):
        for number, pricing in enumerate((
            {"prompt": "0.002", "completion": "0"},
            {"prompt": 0.002, "completion": 0},
            {"prompt": "0", "completion": "0"},
        )):
            with self.subTest(pricing):
                self.client = self.start()
                self.prices(**pricing)
                cost = 0.006 if number < 2 else 0
                details = self.details(f"{number}", models=[ECO, LUNA])
                self.assertEqual(details["answers"][1]["estimated_cost_usd"], cost)
                self.assertTrue(details["cost_complete"])
                self.assertEqual(details["estimated_total_cost_usd"], round(cost + 0.00000069, 8))
                self.gateway.rules.clear()

    def test_only_unknown_prices_make_no_sum(self):
        event = {"choices": [{"delta": {"content": "hi"}, "finish_reason": "stop"}]}
        self.gateway.next("/chat/completions", *[lambda http, _: http.stream([event])] * 2)
        details = self.details(models=[ECO, LUNA])
        self.assertEqual(len(details["unknown_costs"]), 2)
        self.assertFalse([name for name in details if name.endswith("total_cost_usd")])

    def test_the_total_says_that_searches_are_missing(self):
        details = self.details(models=[ECO, LUNA], web_search=True)
        self.assertFalse(details["cost_complete"])
        self.assertIn("web search", details["unknown_costs"][0]["reason"])
        self.assertIn("estimated_known_subtotal_cost_usd", details)

    def test_no_model_answers(self):
        self.gateway.blocked = {ECO: (402, ""), LUNA: (402, "")}
        said = self.fails(models=[ECO, LUNA])
        self.assertIn("No model answered", said)
        self.assertEqual(said.count("HTTP 402"), 2)

    def test_the_price_of_several_models_has_a_total(self):
        shown = self.client.said(
            CHAT,
            {
                "prompt": "안녕" * 500,
                "models": [ECO, LUNA],
                "max_output_tokens": 1000,
                "estimate_only": True,
            },
        )
        eco, luna = shown["models"]
        self.assertEqual((eco["model"], luna["model"]), (ECO, LUNA))
        self.assertEqual(eco["estimated_input_cost_usd"], 0.00003003)
        self.assertEqual(eco["estimated_cost_at_full_length_usd"], 0.00015003)
        self.assertEqual(shown["total_estimated_input_cost_usd"], 0.00013013)
        self.assertEqual(shown["total_estimated_cost_at_full_length_usd"], 0.00075013)
        self.assertEqual(self.paid(), [])

    def test_several_models_go_with_no_other_choice(self):
        self.assertIn("models alone", self.fails(models=[ECO, LUNA], model=HAIKU))
        self.assertIn("models alone", self.fails(models=[ECO, LUNA], fallbacks=[HAIKU]))
        self.assertIn("two different", self.fails(models=[ECO, ECO]))
        self.assertEqual(self.paid(), [])

    # -- web search --

    def test_web_search(self):
        self.gateway.next("/responses", error(400, "", "Unknown tool type web_search"))
        details = self.details("news?", web_search=True)
        self.assertEqual((details["model"], details["searches"]), (ECO, 1))
        self.assertEqual(details["sources"], ["https://example.com/news"])
        self.assertIn("leaves out the web search: $0.007 per search", details["note"])
        self.assertIn("opengateway_generation_cost with resp_1", details["note"])
        self.assertEqual(self.sent("/responses", 0)["tools"], [{"type": "web_search"}])
        self.assertEqual(self.sent("/responses", 1)["tools"], [{"type": "web_search_preview"}])
        self.assertEqual(self.sent("/responses")["tool_choice"], "required")
        # Claude Haiku's page names no price for a search, so it doesn't stand in unasked.
        self.assertEqual(self.lines("/responses"), [[ECO, LUNA]] * 2)

    def test_the_stand_in_for_a_search_has_its_own_price(self):
        self.gateway.blocked[ECO] = (429, "")
        details = self.details(web_search=True)
        self.assertEqual((details["model"], details["estimated_cost_usd"]), (LUNA, 0.0000022))
        self.assertIn("could not answer", details["note"])
        self.assertIn("$0.010 per search", details["note"])

    def test_a_model_that_cannot_search_is_passed_over(self):
        refusal = error(400, "", "This model does not support the web_search tool")
        self.gateway.next("/responses", refusal, refusal)
        details = self.details(web_search=True, fallbacks=[LUNA, HAIKU])
        self.assertEqual((details["model"], details["instead_of"]), (LUNA, ECO))
        self.assertEqual(self.lines("/responses")[-1], [LUNA, HAIKU])
        self.assertEqual(self.sent("/responses")["tools"], [{"type": "web_search"}])

    def test_an_answer_without_a_search_is_marked(self):
        done = {"id": "resp_2", "model": ECO, "status": "completed", "output": []}
        events = [
            {"type": "response.output_text.delta", "delta": "I guess"},
            {"type": "response.completed", "response": done},
        ]
        self.gateway.next("/responses", lambda http, _: http.stream(events, done=False))
        note = self.details("news?", web_search=True)["note"]
        self.assertIn("Nothing shows that the model searched", note)

    # -- prices --

    def test_chat_price_sends_nothing(self):
        shown = self.client.said(CHAT, {"prompt": "안녕" * 500, "estimate_only": True})
        self.assertIn("$0.03 in, $0.12 out", shown["price"])
        self.assertEqual(shown["about_input_tokens"], 1001)
        self.assertEqual(shown["estimated_input_cost_usd"], 0.00003003)
        self.assertEqual([spare["model"] for spare in shown["if_blocked"]], [LUNA, HAIKU])
        self.assertIn("$0.1 in, $0.5 out", shown["if_blocked"][0]["price"])
        search = {"prompt": "x", "estimate_only": True, "web_search": True}
        shown = self.client.said(CHAT, search)
        self.assertIn("$0.007 per search", shown["web_search"])
        self.assertEqual([spare["model"] for spare in shown["if_blocked"]], [LUNA])
        self.assertEqual(self.paid(), [])

    def test_other_prices_send_nothing(self):
        question = {"id": "q", "type": "yes_no", "question": "Is it spam?"}
        for name, arguments, cost in (
            ("start_video", {"prompt": "waves", "seconds": 10}, 0.8),
            ("start_video", {"prompt": "waves", "resolution": "480p"}, 0.228),
            ("text_to_speech", {"text": "가" * 1000}, 0.01),
            ("generate_image", {"prompt": "a cat", "n": 3}, 0.03),
            ("transcribe", {"audio": self.media("a.mp3", b"ID3" + b"\0" * 99)}, None),
            ("decide", {"content": "x", "questions": [question]}, None),
            ("embed", {"texts": ["a", "b"]}, None),
        ):
            with self.subTest(name):
                arguments = dict(arguments, estimate_only=True)
                shown = self.client.said(f"opengateway_{name}", arguments)
                self.assertIn("Nothing was sent", shown["estimate_only"])
                self.assertEqual(shown.get("estimated_cost_usd"), cost)
                self.assertTrue(cost or shown["price"])
        self.assertEqual(self.paid(), [])

    def test_results_name_their_cost(self):
        said = self.client.said("opengateway_text_to_speech", {"text": "가" * 1000})
        self.assertEqual(said["estimated_cost_usd"], 0.01)
        said = self.client.said("opengateway_generate_image", {"prompt": "a cat", "n": 2})
        self.assertEqual(said["estimated_cost_usd"], 0.02)

    # -- judgments, which both servers have to put into OpenGateway's own form --

    def test_a_score_has_two_to_ten_levels(self):
        wrong = ((["a"], "at least 2"), (["a"] * 11, "at most 10"), (None, "two to ten"))
        for levels, words in wrong:
            question = {"id": "q", "type": "score", "question": "How?"}
            if levels:
                question["levels"] = levels
            arguments = {"content": "x", "questions": [question]}
            self.assertIn(words, self.client.refused("opengateway_decide", arguments))
        self.assertEqual(self.paid(), [])
        question["levels"] = [str(number) for number in range(10)]
        self.client.said("opengateway_decide", arguments)

    def test_questions_are_sent_the_way_openGateway_wants_them(self):
        questions = [
            {"id": "spam", "type": "yes_no", "question": "Spam?", "yes_means": "An advert"},
            {
                "id": "team",
                "type": "choice",
                "question": "Which?",
                "options": [{"name": "billing", "description": "Money"}, {"name": "sales"}],
            },
            {"id": "haste", "type": "score", "question": "Urgent?", "levels": ["low", "high"]},
        ]
        arguments = {"content": '{"a": 1}', "questions": questions}
        said = self.client.said("opengateway_decide", arguments)
        self.assertEqual(said["answers"]["spam"], {"type": "yes_no", "probability_of_yes": 0.9})
        body = self.sent("/decisions")
        self.assertEqual(body["state"], {"a": 1})
        self.assertEqual(
            body["questions"],
            {
                "spam": {
                    "type": "noul",
                    "instructions": "Spam?",
                    "criteria": {"true": "An advert", "false": None},
                },
                "team": {
                    "type": "choice",
                    "instructions": "Which?",
                    "criteria": {"billing": "Money", "sales": None},
                },
                "haste": {"type": "score", "instructions": "Urgent?", "criteria": ["low", "high"]},
            },
        )


class LocalChatTest(SameOnBothServers, ChatCase):
    def media(self, name, raw):
        return self.file(name, raw)

    # -- conversations --

    def kept(self):
        folder = os.path.join(self.folder, "data", "conversations")
        return [os.path.join(folder, name) for name in sorted(os.listdir(folder))]

    def test_a_chat_is_carried_on(self):
        picture = self.file("a.png", png())
        options = {"system": "Be brief", "reasoning_effort": "low", "model": LUNA}
        first = self.details("one", images=[picture], **options)
        before = self.sent("/chat/completions")
        self.gateway.cached = 2
        self.client.close()
        self.client = self.start()  # Another session of the app.
        said, second = self.ask("two", conversation=first["conversation"])
        self.assertEqual((said, second["tokens_cached"]), ("You said: two", 2))
        body = self.sent("/chat/completions")
        # To the letter what went out before, or the cache would not know it.
        length = len(before["messages"])
        self.assertEqual(json.dumps(body["messages"][:length]), json.dumps(before["messages"]))
        self.assertEqual([m["role"] for m in body["messages"][length:]], ["assistant", "user"])
        self.assertEqual((body["model"], body["reasoning_effort"]), (LUNA, "low"))
        self.details("three", conversation=second["conversation"], model=ECO)
        body = self.sent("/chat/completions")
        self.assertEqual((body["model"], len(body["messages"])), (ECO, 6))

    def test_two_questions_after_one_answer_stay_apart(self):
        first = self.details("one")["conversation"]
        for prompt in ("two", "other", "two"):
            self.details(prompt, conversation=first)
            asked = [m["content"] for m in self.sent("/chat/completions")["messages"]]
            self.assertEqual(asked, ["one", "You said: one", prompt])
        self.assertEqual(len(self.kept()), 4)

    def test_a_search_is_carried_on(self):
        first = self.details("news?", web_search=True)
        self.details("more?", web_search=True, conversation=first["conversation"])
        user, answer, _ = self.sent("/responses")["input"]
        self.assertEqual(user["content"], [{"type": "input_text", "text": "news?"}])
        self.assertEqual(answer["role"], "assistant")
        self.assertEqual(
            answer["content"], [{"type": "output_text", "text": "Hello from responses"}]
        )

    def test_the_model_that_was_asked_is_asked_again(self):
        self.gateway.blocked[ECO] = (429, "")
        first = self.details()
        self.assertEqual(first["model"], LUNA)
        self.gateway.blocked = {}
        self.assertEqual(self.details(conversation=first["conversation"])["model"], ECO)

    def test_one_of_several_answers_is_carried_on(self):
        _, sol = self.details("one", models=[ECO, SOL])["answers"]
        self.assertEqual(self.details("two", conversation=sol["conversation"])["model"], SOL)
        self.details("three", conversation=sol["conversation"], models=[ECO, LUNA])
        for number in (-1, -2):
            self.assertEqual(len(self.sent("/chat/completions", number)["messages"]), 3)

    def test_cached_tokens_are_cheaper(self):
        self.gateway.cached = 1
        details = self.details(model=SOL)
        self.assertEqual(details["estimated_cost_usd"], 0.000044)  # Its cached price is unknown.
        details = self.details(web_search=True)
        self.assertEqual((details["tokens_in"], details["tokens_cached"]), (2, 1))
        self.assertEqual(details["estimated_cost_usd"], 0.00000051)

    def test_the_price_of_going_on_counts_all_turns(self):
        first = self.details("a" * 400)["conversation"]
        shown = self.client.said(
            CHAT, {"prompt": "b" * 400, "conversation": first, "estimate_only": True}
        )
        self.assertEqual(shown["about_input_tokens"], (400 + 10 + 400 + 400) // 4 + 1)
        self.assertIn("As if nothing came from the model's cache", shown["note"])

    def test_chats_are_private_and_expire(self):
        first = self.details(f"my key is {KEY}")["conversation"]
        second = self.details(conversation=first)["conversation"]
        for path in self.kept():
            self.assertNotIn(KEY.encode(), self.read(path))
            if os.name != "nt":
                self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
                self.assertEqual(os.stat(os.path.dirname(path)).st_mode & 0o777, 0o700)
        almost, over = time.time() - 23 * 3600, time.time() - 25 * 3600
        for path in self.kept():
            os.utime(path, (almost, almost))
        self.details(conversation=second)  # Using a chat keeps all of it for another day.
        self.assertTrue(all(os.stat(path).st_mtime > almost + 60 for path in self.kept()))
        os.utime(next(p for p in self.kept() if first in p), (over, over))
        paid = len(self.paid())
        self.assertIn("kept for 24 hours", self.fails(conversation=second))
        for path in self.kept():
            os.utime(path, (over, over))
        self.start().request("ping")
        self.assertEqual(self.kept(), [])
        for wrong in ("../../secret", "0123456789abcdef"):
            self.assertIn("has no conversation", self.fails(conversation=wrong))
        self.assertEqual(len(self.paid()), paid)

    def test_the_standing_instructions_stay(self):
        first = self.details(system="Be brief")["conversation"]
        self.assertIn("system can't change", self.fails(conversation=first, system="Be long"))

    def test_keeping_chats_can_be_switched_off(self):
        self.client = self.start(OPENGATEWAY_KEEP_CHATS="off")
        self.assertNotIn("conversation", self.details())
        self.assertFalse(os.path.exists(os.path.join(self.folder, "data", "conversations")))

    def test_an_answer_that_cannot_be_kept_still_arrives(self):
        os.makedirs(os.path.join(self.folder, "data"), exist_ok=True)
        self.file(os.path.join("data", "conversations"), b"in the way")
        said, details = self.ask()
        self.assertEqual(said, "You said: hi")
        self.assertIn("can't be carried on", details["note"])

    def test_long_answers_of_several_models_go_to_one_file(self):
        said, details = self.ask("x" * 20_000, models=[ECO, LUNA])
        self.assertLess(len(said), 10_000)
        self.assertIn(f"## {LUNA}\n\nYou said: xxx", said)
        self.assertIn("only the start is shown", details["note"])
        self.assertGreater(len(self.read(details["saved_to"])), 40_000)

    # -- text files --

    def test_text_files_go_under_the_prompt(self):
        notes = self.file("notes.md", "첫 줄\n둘째 줄".encode())
        windows = self.file("windows.txt", "윈도우".encode("utf-16"))
        self.ask("요약해줘", files=[notes, windows])
        asked = self.sent("/chat/completions")["messages"][0]["content"]
        expected = "요약해줘\n\n--- notes.md ---\n첫 줄\n둘째 줄\n\n--- windows.txt ---\n윈도우"
        self.assertEqual(asked, expected)

    def test_files_with_secrets_are_not_sent(self):
        os.mkdir(os.path.join(self.folder, ".ssh"))
        private = "-----BEGIN PRIVATE KEY-----"
        for name, words in (
            (".env.local", "A=1"),
            ("id_rsa", "x"),
            ("server.pem", "x"),
            ("credentials.json", "{}"),
            ("mcp_config.json", "{}"),
            (".ssh/config", "Host x"),
            ("notes.txt", private),
            ("windows.txt", private.encode("utf-16")),
            ("settings.py", f"OPENGATEWAY = '{KEY}'"),
            ("photo.txt", png()),
        ):
            with self.subTest(name):
                raw = words if isinstance(words, bytes) else words.encode()
                self.assertIn("not sent", self.fails(files=[self.file(name, raw)]))
        self.assertIn("Web addresses", self.fails(files=["https://example.com/a.txt"]))
        self.assertIn("absolute path", self.fails(files=["notes.txt"]))
        self.assertIn("larger", self.fails(files=[self.file("big.txt", b"a" * (4 << 20) + b"b")]))
        half = self.file("half.txt", b"a" * (3 << 20))
        self.assertIn("at most 4 MiB", self.fails(files=[half, half]))
        self.assertEqual(self.paid(), [])

    @unittest.skipIf(os.name == "nt", "needs the right to make links")
    def test_a_link_to_a_secret_is_not_sent(self):
        link = os.path.join(self.folder, "harmless.txt")
        os.symlink(self.file("id_ed25519", b"x"), link)
        self.assertIn("not sent", self.fails(files=[link]))

    def test_the_users_own_stand_ins_win(self):
        self.client = self.start(OPENGATEWAY_CHAT_FALLBACKS=f"{HAIKU}, {SOL}")
        self.details()
        self.assertEqual(self.lines(), [[ECO, HAIKU]])  # Sol isn't on this endpoint.
        self.details(web_search=True)
        self.assertEqual(self.lines("/responses"), [[ECO, HAIKU, SOL]])
        self.client = self.start(OPENGATEWAY_CHAT_FALLBACKS="none")
        self.details("ho")
        self.assertEqual(self.lines()[-1], [ECO])

    def test_a_missing_catalog_does_not_stop_a_chat(self):
        self.gateway.next("/models", *[error(500, "")] * 9)
        said, details = self.ask()
        self.assertEqual((said, details["model"]), ("You said: hi", ECO))
        self.client = self.start(OPENGATEWAY_API_KEY=None)
        shown = self.client.said(CHAT, {"prompt": "hi", "estimate_only": True})
        self.assertIn("price", shown)

    def test_a_reused_answer_keeps_its_note(self):
        self.gateway.blocked[ECO] = (429, "")
        numbers = [
            self.client.begin("tools/call", {"name": CHAT, "arguments": {"prompt": "twice"}})
            for _ in range(2)
        ]
        found = [self.client.wait(n)["result"]["content"][1]["text"] for n in numbers]
        self.assertEqual(sum("not billed again" in text for text in found), 2 - len(self.lines()))
        self.assertTrue(all("could not answer" in text for text in found))


@unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
class WorkerChatTest(SameOnBothServers, ChatCase):
    def start(self, **env):
        server = os.path.join(ROOT, "tests", "worker_server.mjs")
        settings = {"OPENGATEWAY_API_KEY": KEY, "OPENGATEWAY_BASE_URL": self.gateway.url}
        client = Client(dict(settings, **env), server, shutil.which("node"))
        self.addCleanup(client.close)
        return client

    def media(self, name, raw):
        import base64

        return "data:audio/mpeg;base64," + base64.b64encode(raw).decode()

    def test_it_takes_no_files(self):
        self.assertIn("Unknown argument(s)", self.fails(files=["/etc/hosts"]))

    def test_it_keeps_no_conversations(self):
        self.assertIn("keeps no conversations", self.fails(conversation="0123456789abcdef"))
        self.assertEqual(self.paid(), [])

    def test_the_same_request_is_billed_once(self):
        self.gateway.blocked[ECO] = (429, "")
        self.details()
        again = self.client.call(CHAT, {"prompt": "hi"})["content"]
        self.assertEqual(json.loads(again[1]["text"])["instead_of"], ECO)
        self.assertIn("not billed again", again[2]["text"])
        self.assertEqual(len(self.lines()), 1)

    def test_pictures_of_the_same_size_are_not_mixed_up(self):
        import base64

        for color in ((1, 2, 3), (3, 2, 1)):
            picture = "data:image/png;base64," + base64.b64encode(png(color=color)).decode()
            arguments = {"prompt": "brighter", "images": [picture]}
            self.client.call("opengateway_edit_image", arguments)
        self.assertEqual(len(self.gateway.posts("/images/edits")), 2)


if __name__ == "__main__":
    unittest.main()
