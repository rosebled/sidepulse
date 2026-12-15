"""Claude's question remains visible while a background task keeps running."""
import pytest

from sidepulse.models import AgentMode
from sidepulse.program_adapter import hook_report
from sidepulse.program_presentation import ProgramMonitor
from sidepulse.program_status import ProgramState


def payload(event, tool=None, **fields):
    return {'session_id': 'question-session', 'hook_event_name': event,
            'tool_name': tool, **fields}


def question(event='PreToolUse', **fields):
    return payload(event, 'AskUserQuestion', tool_use_id='question-call', tool_input={
        'questions': [{'question': 'Which angle sensor should go on the bottom side?'}],
    }, **fields)


def test_recorded_question_with_parallel_subagent():
    # The fork feeds hooks to the daemon's monitor (not hook_report), which keeps
    # a subagent on its own row, so its tools can't clear the parent's question.
    from sidepulse.collector import LiveAgentMonitor
    from sidepulse.daemon_sessions import DaemonSessions, mirrored_update

    daemon = DaemonSessions(ProgramState(publisher='mac'),
                            monitor=LiveAgentMonitor(recover_on_init=False), start_t3=False)
    daemon.monitor.hide_temp_sessions = False

    def parent_mode():
        return next(row.mode for row in daemon.snapshot().statuses
                    if row.agent_id == 'claude:session:question-session')

    try:
        daemon.ingest_line('claude', payload('UserPromptSubmit', cwd='/tmp/project', prompt='go'))
        for row in [
            question(), question('PermissionRequest'),
            payload('Notification', notification_type='permission_prompt',
                    message='Claude needs your permission to use AskUserQuestion'),
            payload('PostToolUse', 'Bash', agent_id='background'),
            payload('PreToolUse', 'Bash', agent_id='background'),
            payload('PostToolUseFailure', 'Bash', agent_id='background'),
            payload('SubagentStop', agent_id='background'),
            question('PostToolUse', agent_id='background'),
            # A tool the parent itself started in parallel keeps reporting.
            payload('PreToolUse', 'Bash'), payload('PostToolUse', 'Bash'),
        ]:
            daemon.ingest_line('claude', {'cwd': '/tmp/project', **row})
            # PermissionRequest must not flash Working inside the Codex settle window.
            assert parent_mode() == AgentMode.WAITING_FOR_INPUT, row
            parent = next(r for r in daemon.snapshot().statuses
                          if r.agent_id == 'claude:session:question-session')
            # Phones and the relay see a question, not a permission prompt.
            assert mirrored_update(parent, 'mac')['status']['kind'] == 'question', row
        daemon.ingest_line('claude', {'cwd': '/tmp/project', **question('PostToolUse')})
        assert parent_mode() == AgentMode.WORKING
    finally:
        daemon.close()


@pytest.mark.parametrize('event,expected', [
    ('PostToolUse', AgentMode.WORKING),
    ('PostToolUseFailure', AgentMode.BLOCKED_ERROR),
    ('UserPromptSubmit', AgentMode.WORKING),
    ('Stop', AgentMode.COMPLETED),
    ('Interrupt', AgentMode.IDLE_READY),
    ('SessionEnd', AgentMode.COMPLETED),
])
def test_question_release(event, expected):
    state = ProgramState()
    try:
        state.submit(hook_report('claude', question()))
        state.submit(hook_report('claude', question(event)))
        assert state.statuses()[0].mode == expected
    finally:
        state.close()


def test_question_pretool_classification_in_transcript_fallback(tmp_path):
    from datetime import datetime, timezone
    from sidepulse.collector import claude_transcript_event, mode_for_event
    record = claude_transcript_event({
        'type': 'assistant', 'message': {'content': [
            {'type': 'tool_use', 'name': 'AskUserQuestion', 'id': 'question-call',
             'input': question()['tool_input']}]},
    }, session_id='question-session', timestamp=datetime.now(timezone.utc), path=tmp_path/'session.jsonl')
    assert mode_for_event(record) == AgentMode.WAITING_FOR_INPUT
