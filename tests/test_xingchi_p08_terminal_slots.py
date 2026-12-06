"""Terminal strings certify each output/part slot before global suffix completion."""
from copy import deepcopy
import asyncio
import json
import sys

import pytest
from tests.helpers.xingchi_protocol import gateway as g
from tests.test_xingchi_p08_egress_contract import COUNTS, Source, State, Sink, objects, relay, terminal, wire

CHANNELS=["content","refusal","reasoning_summary","reasoning_text"]

def part(channel,value):
    typ,field={"content":("output_text","text"),"refusal":("refusal","refusal"),
               "reasoning_summary":("summary_text","text"),"reasoning_text":("reasoning_text","text")}[channel]
    return {"type":typ,field:value}

def item(channel,identity,values):
    parts=[part(channel,value) for value in values]
    if channel in {"content","refusal"}: return {"type":"message","id":identity,"role":"assistant","content":parts}
    return {"type":"reasoning","id":identity,"summary" if channel=="reasoning_summary" else "content":parts}

def delta(channel,value,output_index=None,identity=None,part_index=0):
    typ={"content":"output_text","refusal":"refusal","reasoning_summary":"reasoning_summary_text","reasoning_text":"reasoning_text"}[channel]
    event={"type":"response."+typ+".delta","delta":value}
    if output_index is not None: event["output_index"]=output_index
    if identity is not None: event["item_id"]=identity
    event["summary_index" if channel=="reasoning_summary" else "content_index"]=part_index
    return event

def check_boundary(monkeypatch,events,channel,stream,*,error,expected):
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
    return state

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
