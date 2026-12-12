import json
from types import SimpleNamespace

from local_coding_agent.context_manager import focus_large_read
from local_coding_agent.controller import Controller
from local_coding_agent.prescriptions import test_failure_prescription as feedback
from local_coding_agent.quality import run_quality
from local_coding_agent.task import TaskEnvelope


def test_large_read_reaches_model_as_bounded_excerpt(tmp_path):
    seen = []
    menus = []

    class Model:
        profile = SimpleNamespace(num_ctx=8192)

        def chat(self, messages, *, tools):
            if not seen and messages[-1]["role"] != "tool":
                return {"message": {"role": "assistant", "tool_calls": [
                    {"function": {"name": "read_file", "arguments": {"path": "large.cs"}}}
                ]}}
            seen.append(json.loads(messages[-1]["content"]))
            menus.append([tool["function"]["name"] for tool in tools])
            if len(seen) == 1:
                return {"message": {"role": "assistant", "tool_calls": [
                    {"function": {"name": "search_text", "arguments": {"query": "FOO_777"}}}
                ]}}
            return {"message": {"role": "assistant", "content": "{}"}}

    filler = "// unrelated code\n" * 800
    (tmp_path / "large.cs").write_text(
        filler + '\titems["FOO_777"] = Empty();\n' + filler + "Store.Insert(item);\n" + filler
    )
    task = TaskEnvelope(id="test", goal="Implement FOO_777 and insert item", files=("large.cs",))
    run_quality(task, lambda _: Controller(Model(), str(tmp_path), max_turns=3))
    result = seen[0]
    assert result["truncated"]
    assert result["total_lines"] == 2402
    assert set(menus[0]) == {"search_text", "propose_patch"}
    assert set(menus[1]) == {"search_text", "propose_patch"}
    assert '\titems["FOO_777"] = Empty();' in result["content"]
    assert "Store.Insert(item);" in json.dumps(result)
    assert len(json.dumps(result).encode()) <= 8192


def test_excerpt_prefers_new_calls_over_repeated_constructors():
    text = "FOO_777 = new Entry();\n" + "".join(
        f"item{i} = new Entry();\n" for i in range(500)
    ) + "store.Insert(value);\n"
    result = focus_large_read({"content": text}, "Insert FOO_777 in Entry", 4096)
    assert "store.Insert(value);" in result["other_matching_lines"]


def test_short_read_unchanged_and_partial_read_does_not_invent_file_length():
    short = {"path": "app.py", "content": "x = 1", "truncated": False}
    assert focus_large_read(short, "Fix x", 4096) is short
    partial = {**short, "content": "функция()\n" * 800, "truncated": True}
    result = focus_large_read(partial, "No matching identifier", 4096)
    assert "total_lines" not in result
    assert result["truncated"] and partial["content"].startswith(result["content"])
    assert 2000 <= len(json.dumps(result, ensure_ascii=False).encode()) <= 4096


def test_dotnet_error_survives_trailing_build_noise():
    line = r"C:\tmp\scratch\src\Code.cs(42,8): error CS0117: 'Type' has no 'Foo' [C:\tmp\App.csproj]"
    output = line + "\n" + ("build summary\n" * 20)
    issues = feedback([dict(passed=False, exit_code=1, stdout=output)], ["src/Code.cs"])["issues"]
    assert "src/Code.cs(42,8): error CS0117: 'Type' has no 'Foo'" in issues
