
import json
from pathlib import Path
import tempfile
import unittest

import agent_log
from acceptance import Acceptance
from example import make_example
import log_follow
import openrouter_usage
from provider_usage import Meter


class ProviderTests(unittest.TestCase):
    def test_real_shapes_normalize_native_and_compatible_counters(self):
        deep=Meter("deepseek-api")
        deep.consume({"id":"chat-native","model":"deepseek-chat","usage":{
            "prompt_tokens":120,"completion_tokens":23,"prompt_cache_hit_tokens":40,
            "completion_tokens_details":{"reasoning_tokens":8}}})
        self.assertEqual(deep.usage(),{"input_tokens":120,"cached_input_tokens":40,
                                      "output_tokens":23,"reasoning_output_tokens":8})
        self.assertEqual(deep.public()["amounts"], {})
        kimi=Meter("kimi-api")
        kimi.consume({"id":"cmpl-moon","model":"kimi-k3","usage":{
            "prompt_tokens":53,"completion_tokens":12,"prompt_tokens_details":{"cached_tokens":10}}})
        self.assertEqual(kimi.public()["by_model"][0]["provider"],"Moonshot")
        self.assertEqual(kimi.usage(),{"input_tokens":53,"output_tokens":12,"cached_input_tokens":10})
        meter=Meter("provider-api")
        for provider in ("api.alternative.test","api.another.test"):
            meter.consume({"provider":provider,"response":{"id":"same-id","model":"deepseek-chat","usage":{
                "input_tokens":10,"output_tokens":3}},"charge":{"currency":"EUR","amount":"0.0052"}})
        self.assertEqual(meter.public()["amounts"],{"EUR":"0.0104"})
        self.assertEqual(len(meter.public()["by_model"]),2)

    def test_api_sse_uses_final_counts_and_excludes_transcript(self):
        path=Path("unused")
        private="UNSTORED_PRIVATE_TEXT"
        records=[
            {"type":"message_start","message":{"id":"m1","model":"deepseek-chat","content":[private],
                 "usage":{"input_tokens":61,"cache_read_input_tokens":10}}},
            {"type":"message_delta","usage":{"output_tokens":35}},
            {"type":"message_stop"},
            {"type":"message_stop"},
        ]
        data=("".join("event: message\ndata: "+json.dumps(e)+"\n\n" for e in records)).encode()
        state=agent_log.read_log(path,"deepseek-api",data)
        self.assertEqual(state.usage,{"input_tokens":71,"cached_input_tokens":10,"output_tokens":35})
        self.assertNotIn(private,json.dumps(state.provider_data))
        self.assertEqual(agent_log.classify(state)[0],"completed")

    def test_cursor_per_conversation_and_included_not_billed(self):
        row={"conversationId":"one","requestId":"req-1","model":"gemini","isChargeable":True,
             "chargedCents":1.25,"tokenUsage":{"inputTokens":7,"cacheWriteTokens":2,"cacheReadTokens":5,
                                              "outputTokens":3}}
        other={**row,"requestId":"req-2","isChargeable":False,"kind":"Included in subscription"}
        state=Meter("cursor-usage")
        state.consume({"usageEvents":[row,other]})
        p=state.public()
        self.assertEqual(p["amounts"],{"USD":"0.0125"})
        self.assertEqual(p["usage"]["input_tokens"],28)
        self.assertEqual((p["covered"],p["by_model"][0]["included"]),(2,1))
        with self.assertRaisesRegex(ValueError,"one Cursor conversation"):
            Meter("cursor-usage").consume({"usageEvents":[row,{**other,"conversationId":"foreign"}]})
        invalid=agent_log.read_log(Path("unused"),"cursor-usage",json.dumps({"conversationId":"one",
            "usageEvents":[row,{**other,"conversationId":"foreign"}]}).encode())
        self.assertIsNone(invalid.usage)
        self.assertIsNone(invalid.provider_data)

    def test_gemini_json_and_jsonl_public_usage(self):
        records=[{"sessionId":"g-1","projectHash":"private"}, {"type":"user","id":"p1","content":"PRIVATE"},
                 {"type":"gemini","id":"g1","model":"gemini-flash","tokens":{
                    "input":80,"output":10,"cached":12,"tool":4,"thoughts":5,"total":99}},
                 {"$patch":{"id":"g1","content":"PRIVATE"}}]
        snapshots=(json.dumps({**records[0],"messages":records[1:3]}).encode(),
                   "".join(json.dumps(e)+"\n" for e in records).encode())
        for data in snapshots:
            run=agent_log.read_log(Path("unused"),"gemini-session",data)
            self.assertEqual(run.usage,{"input_tokens":84,"cached_input_tokens":12,"output_tokens":15,
                                        "reasoning_output_tokens":5})
            self.assertNotIn("PRIVATE",json.dumps(run.provider_data))
            self.assertEqual(agent_log.classify(run)[0],"completed")


class CardProviderTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        repo=make_example.build(self.root/"sample")
        cfg=self.root/"config.json"
        cfg.write_text(json.dumps({"checks":{"progress":{"version":"1","cwd":".","timeout":20,
                         "argv":["{python}","-B","-m","unittest","-v"]}}}),encoding="utf-8")
        self.app=Acceptance(self.root/"cards.sqlite")
        self.addCleanup(self.app.db.close)
        for task in ("T-1","T-2"):
            self.app.create({"id":task,"goal":"Record usage","repo":str(repo),"config":str(cfg),
                             "check":"progress","base":"main","criteria":[{"id":"C1","label":"Suite"}]},self.root)

    def test_actual_currencies_and_cross_card_duplicate(self):
        a=self.root/"requests.json"
        packet={"provider":"Inference-host","account":"team-a","response":{"id":"req-99","model":"kimi-example",
                "usage":{"prompt_tokens":9,"completion_tokens":7}},"charge":{"amount":"0.0123","currency":"EUR"}}
        a.write_text(json.dumps(packet),encoding="utf-8")
        agent_log.attach(self.app,"T-1",a,"provider-api")
        self.assertEqual(self.app.status("T-1")["reported_charge"]["currencies"],{"EUR":"0.0123"})
        agent_log.attach(self.app,"T-2",a,"provider-api")
        self.assertEqual(self.app.status("T-2")["reported_charge"]["currencies"],{})
        self.assertIsNone(self.app.status("T-2")["runs"][0]["usage"])

    def test_openrouter_request_in_two_formats_has_one_billed_owner(self):
        path = self.root / "wrapped.json"
        generation = "gen-shared-source0000"
        path.write_text(json.dumps({"provider":"openrouter","response":{"id":generation,
                        "model":"deepseek/test","usage":{"input_tokens":3,"output_tokens":1}},
                        "charge":{"amount":"0.02","currency":"USD"}}), encoding="utf-8")
        run = agent_log.attach(self.app,"T-1",path,"provider-api")
        receipt = self.root / "receipt.json"
        receipt.write_text(json.dumps({"id":generation,"model":"deepseek/test","total_cost":0.02}),encoding="utf-8")
        self.assertEqual(openrouter_usage.attach(self.app.db,"T-1",receipt)["added"],1)
        self.assertEqual(self.app.status("T-1")["reported_charge"]["currencies"],{"USD":"0.02"})
        claude = self.root / "claude.jsonl"
        events=[{"type":"system","subtype":"init","session_id":"separate-external"},
                {"type":"assistant","request_id":generation,"message":{"id":"m1","content":[]}},
                {"type":"result","subtype":"success","is_error":False,"result":"done",
                 "usage":{"input_tokens":3,"output_tokens":1}}]
        claude.write_text("".join(json.dumps(event)+"\n" for event in events),encoding="utf-8")
        alias = agent_log.attach(self.app,"T-1",claude,"claude")
        self.assertNotEqual(run,alias)
        status=self.app.status("T-1")
        self.assertEqual(status["usage"]["total"]["input_tokens"],3)
        self.assertIsNone(status["runs"][-1]["usage"])
        self.assertEqual(status["runs"][-1]["live"]["excluded_usage"]["input_tokens"],3)
        self.assertEqual(openrouter_usage.attach(self.app.db,"T-1",receipt)["repeated"],1)

    def test_existing_openrouter_owner_survives_external_provider_migration(self):
        path = self.root / "old-claude.jsonl"
        generation = "gen-legacy-owner-000"
        events = [{"type":"system","subtype":"init","session_id":"claude-old"},
                  {"type":"assistant","request_id":generation,"message":{"id":"a","content":[]}},
                  {"type":"result","subtype":"success","is_error":False,"result":"done",
                   "usage":{"input_tokens":33,"output_tokens":2}}]
        path.write_text("".join(json.dumps(e)+"\n" for e in events),encoding="utf-8")
        original = agent_log.attach(self.app,"T-1",path,"claude")
        with self.app.db:
            self.app.db.execute("DELETE FROM usage_requests WHERE provider='openrouter' AND source!='agent-log'")
        alternate = self.root / "other.json"
        alternate.write_text(json.dumps({"provider":"OpenRouter","response":{"id":generation,"model":"deepseek/test",
                           "usage":{"input_tokens":33,"output_tokens":2}}}),encoding="utf-8")
        agent_log.attach(self.app,"T-2",alternate,"provider-api")
        self.assertIsNone(self.app.status("T-2")["runs"][0]["usage"])
        self.assertEqual(self.app.db.execute("SELECT run FROM usage_requests WHERE provider='openrouter'").fetchone()[0],original)

    def test_gemini_rewrites_snapshot_without_recounting(self):
        path=self.root/"session.json"
        data={"sessionId":"gemini-1","messages":[]}
        path.write_text(json.dumps(data),encoding="utf-8")
        run,owner=log_follow.start(self.app,"T-1",path,"gemini-session")
        worker=log_follow.Follower(self.app,"T-1",run,owner)
        data["messages"].append({"type":"gemini","id":"one","model":"gemini-example",
                                 "tokens":{"input":12,"output":2},"content":"PRIVATE_BODY"})
        path.write_text(json.dumps(data),encoding="utf-8")
        self.assertTrue(worker.step()[0])
        self.assertEqual(self.app.status("T-1")["runs"][0]["usage"]["input_tokens"],12)
        data["messages"].append({"type":"gemini","id":"two","model":"gemini-example","tokens":{"input":5,"output":1}})
        path.write_text(json.dumps(data),encoding="utf-8")
        self.assertTrue(worker.step()[0])
        self.assertEqual(self.app.status("T-1")["runs"][0]["usage"]["input_tokens"],17)
        saved=self.app.db.execute("SELECT state FROM log_followers WHERE run=?",(run,)).fetchone()[0]
        self.assertNotIn("PRIVATE_BODY",saved)
