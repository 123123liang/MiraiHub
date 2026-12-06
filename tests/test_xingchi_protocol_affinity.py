"""Protocol terminal certification consumed by the native affinity commit."""
import ast
import asyncio
from copy import deepcopy
import inspect
import json
from pathlib import Path
import pytest
from tests.helpers.xingchi_protocol import gateway as g
from tests.test_xingchi_p08_egress_contract import COUNTS, Source, State, Sink, objects, relay, terminal, wire
from tests.test_xingchi_p08_terminal_slots import CHANNELS, part, item, delta
from tests.helpers.xingchi_protocol import observation as observe
METHODS = ("selection", "lease_started", "lease_finished", "affinity_commit")

@pytest.mark.parametrize("case",["unsupported","conflict","unknown_incomplete","malformed_incomplete"])
@pytest.mark.parametrize("stream",[False,True])
def test_chat_egress_protocol_rejection_blocks_affinity_after_upstream_completed(monkeypatch,case,stream):
    lease=g
    commits=[]
    monkeypatch.setattr(lease.xaccounts,"sticky_commit",lambda *a,**k:commits.append((a,k)) or True)
    events=[];expected="upstream_protocol_error"
    if case=="unsupported": final=terminal([{"type":"web_search_call","result":"synthetic"}])
    elif case=="conflict":
        item={"type":"function_call","id":"fn","call_id":"call","name":"tool","arguments":"{}"}
        events=[{"type":"response.output_item.added","output_index":0,"item":item}]
        final=terminal([{**item,"arguments":'{"value":1}'}])
    else:
        reason="future_reason" if case=="unknown_incomplete" else []
        expected="upstream_incomplete_response" if isinstance(reason,str) else expected
        final=terminal(status="incomplete",incomplete_details={"reason":reason})
    events.append(final)
    state,sink=State(),Sink();source=Source([wire(events),AssertionError("read after terminal")])
    if stream:
        raw=asyncio.run(relay(source,state,sink,True))
        parsed=objects(raw)
        assert [v["error"]["code"] for v in parsed if "error" in v]==[expected]
        assert raw.count(b"data: [DONE]")==1
        assert not [c for v in parsed for c in v.get("choices",[]) if c.get("finish_reason")]
    else:
        raw=g._drain(source,response_state=state,usage_sink=sink)
        assert state["terminal_received"] and state["status"] in {"completed","incomplete"}
        result=g._aggregate(raw,{},"chat","synthetic",sink,response_state=state)
        assert result.status_code==502 and json.loads(result.body)["error"]["code"]==expected
    assert state["error_kind"]==expected and sink==COUNTS
    if expected=="upstream_protocol_error": assert state["status"]=="error" and not state["terminal_received"]
    lease._commit_affinity("synthetic-affinity",7,state,expected="synthetic-generation")
    assert commits==[] and source.reads==source.closes==1


@pytest.mark.parametrize("reason",["max_output_tokens","max_messages","content_filter"])
@pytest.mark.parametrize("borrowed,closed",[(False,False),(True,False),(False,True)])
def test_chat_egress_known_incomplete_uses_existing_lease_predicate(monkeypatch,reason,borrowed,closed):
    lease=g;commits=[]
    monkeypatch.setattr(lease.xaccounts,"sticky_commit",lambda *a,**k:commits.append((a,k)) or True)
    state={};sink={}
    output=asyncio.run(relay(Source([wire([terminal(status="incomplete",incomplete_details={"reason":reason})])]),state,sink))
    assert state["terminal_received"] and not state.get("error_kind")
    assert sum(c.get("finish_reason") is not None for v in objects(output) for c in v.get("choices",[]))==1
    state["client_closed"]=closed
    lease._commit_affinity("synthetic-affinity",7,state,borrowed=borrowed,expected="synthetic-generation")
    assert len(commits)==int(not borrowed and not closed)


def check_boundary(monkeypatch,events,channel,stream,*,error,expected):
    lease=g
    commits=[]
    monkeypatch.setattr(lease.xaccounts,"sticky_commit",lambda *a,**kw:commits.append((a,kw)) or True)
    before=deepcopy(events);state,sink=State(),Sink()
    source=Source([wire(events),AssertionError("read after first terminal")])
    if stream:
        raw=asyncio.run(relay(source,state,sink,True));parsed=objects(raw)
        assert raw.count(b"data: [DONE]")==1
        finishes=[c["finish_reason"] for obj in parsed for c in obj.get("choices",[]) if c.get("finish_reason") is not None]
        failures=[obj["error"]["code"] for obj in parsed if "error" in obj]
        field="reasoning_content" if channel.startswith("reasoning_") else channel
        actual="".join(c.get("delta",{}).get(field,"") for obj in parsed for c in obj.get("choices",[]))
        if error:
            assert finishes==[] and failures==["upstream_protocol_error"]
        else:
            assert finishes==["stop"] and failures==[] and actual==expected
            assert parsed[-1]["choices"]==[] and parsed[-1]["usage"]==COUNTS
    else:
        raw=g._drain(source,response_state=state,usage_sink=sink)
        assert state["terminal_received"] and state["status"]=="completed" and sink.updates==1
        certified=dict(state)
        capture=g._capture_response_event
        def no_recertification(*args,**kw): raise AssertionError("drained terminal was recertified")
        monkeypatch.setattr(g,"_capture_response_event",no_recertification)
        result=g._aggregate(raw,{},"chat","synthetic",sink,response_state=state)
        body=json.loads(result.body)
        if error:
            assert result.status_code==502 and body["error"]["code"]=="upstream_protocol_error"
        else:
            assert result.status_code==200 and state==certified
            field="reasoning_content" if channel.startswith("reasoning_") else channel
            assert body["choices"][0]["message"][field]==expected
            assert body["choices"][0]["finish_reason"]=="stop" and body["usage"]==COUNTS
        monkeypatch.setattr(g,"_capture_response_event",capture)
    assert events==before and sink==COUNTS and sink.updates==1
    assert source.reads==source.closes==1
    if error:
        assert state["status"]=="error" and state["terminal_received"] is False
        assert state["error_kind"]=="upstream_protocol_error"
    else: assert state["terminal_received"] and state["status"]=="completed" and not state.get("error_kind")
    lease._commit_affinity("synthetic-affinity",7,state,expected="synthetic-generation")
    assert len(commits)==(0 if error else 1)

@pytest.mark.parametrize("channel",CHANNELS)
@pytest.mark.parametrize("identity_axis",["output","part"])
@pytest.mark.parametrize("stream",[False,True])
def test_terminal_text_rejects_per_slot_redistribution_even_when_global_join_matches(monkeypatch,channel,identity_axis,stream):
    if identity_axis=="output":
        events=[delta(channel,"a",0,"a"),delta(channel,"bc",1,"b")]
        output=[item(channel,"a",["ab"]),item(channel,"b",["c"])]
    else:
        events=[delta(channel,"a",0,"a",0),delta(channel,"bc",0,"a",1)]
        output=[item(channel,"a",["ab","c"])]
    events.append(terminal(output))
    check_boundary(monkeypatch,events,channel,stream,error=True,expected="abc")

@pytest.mark.parametrize("channel",CHANNELS)
@pytest.mark.parametrize("stream",[False,True])
def test_terminal_text_keeps_legal_slot_prefix_and_emits_only_missing_suffix(monkeypatch,channel,stream):
    events=[delta(channel,"a",0,"a"),delta(channel,"b",1,"b"),
            terminal([item(channel,"a",["a"]),item(channel,"b",["bc"])])]
    check_boundary(monkeypatch,events,channel,stream,error=False,expected="abc")

@pytest.mark.parametrize("channel",CHANNELS)
@pytest.mark.parametrize("stream",[False,True])
def test_terminal_empty_part_collection_preserves_known_delta_without_deletion(monkeypatch,channel,stream):
    events=[delta(channel,"exact",0,"a"),terminal([item(channel,"a",[])])]
    check_boundary(monkeypatch,events,channel,stream,error=False,expected="exact")

@pytest.mark.parametrize("channel",CHANNELS)
@pytest.mark.parametrize("stream",[False,True])
def test_terminal_concrete_empty_string_cannot_replace_emitted_slot(monkeypatch,channel,stream):
    events=[delta(channel,"exact",0,"a"),terminal([item(channel,"a",[""])])]
    check_boundary(monkeypatch,events,channel,stream,error=True,expected="exact")

@pytest.mark.parametrize("channel",CHANNELS)
@pytest.mark.parametrize("stream",[False,True])
def test_terminal_text_preserves_unique_unidentified_slot_adoption(monkeypatch,channel,stream):
    events=[delta(channel,"exa"),terminal([item(channel,"a",["exact"])])]
    check_boundary(monkeypatch,events,channel,stream,error=False,expected="exact")


class RoutingCallerContract(__import__("unittest").TestCase):
    def test_native_caller_argument_contract(self):
        calls = {}
        for node in ast.walk(ast.parse((Path(__file__).resolve().parents[1] / "admin/platform/xingchi/gateway.py").read_text(encoding="utf-8"))):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and ast.unparse(node.func) == "observe.safe" and len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant) and node.args[1].value in METHODS):
                name = node.args[1].value
                self.assertNotIn(name, calls)
                calls[name] = node
        self.assertEqual(set(calls), set(METHODS))
        expected = {
            "lease_started": ["observation", "before", "xaccounts.inflight_of(account_id)", "account_id"],
            "lease_finished": ["self.observation", "xaccounts.inflight_of(self.account_id)", "self.account_id"],
            "affinity_commit": ["observation", "result"],
        }
        for name, values in expected.items():
            actual = [ast.unparse(calls[name].args[0]), *map(ast.unparse, calls[name].args[2:])]
            self.assertEqual(actual, values)
            self.assertEqual(calls[name].keywords, [])
        selection_call = calls["selection"]
        self.assertEqual(ast.unparse(selection_call.args[0]), "observation")
        self.assertEqual(len(selection_call.args), 3)
        decision = selection_call.args[2]
        self.assertIsInstance(decision, ast.DictComp)
        self.assertEqual(ast.literal_eval(decision.generators[0].iter),
                         ("selection_reason", "owner_account_id", "selected_account_id"))
        self.assertEqual(ast.unparse(decision.value), "selection_state.get(name)")
        self.assertEqual(selection_call.keywords, [])
