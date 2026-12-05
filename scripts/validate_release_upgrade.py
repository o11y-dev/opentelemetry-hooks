#!/usr/bin/env python3
"""Installed upgrade/OTLP integration check using synthetic credentials only.

Run from the source checkout with an SDK-enabled Python controller. --python
must point to a disposable virtual environment; the check installs both wheels
there and creates isolated config, registrations and loopback receivers.
"""
import argparse
import concurrent.futures
import gzip
import hashlib
import json
import os
from pathlib import Path
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import grpc
from google.protobuf.json_format import MessageToDict
from opentelemetry.proto.collector.trace.v1 import trace_service_pb2 as trace_pb, trace_service_pb2_grpc as trace_grpc
from opentelemetry.proto.collector.logs.v1 import logs_service_pb2 as logs_pb, logs_service_pb2_grpc as logs_grpc

parser = argparse.ArgumentParser(description="Validate an installed 0.15.0 to candidate upgrade using real loopback OTLP receivers. Use a disposable virtual environment containing the runtime dependencies.")
parser.add_argument('--python', required=True, type=Path)
parser.add_argument('--baseline-wheel', required=True, type=Path)
parser.add_argument('--candidate-wheel', required=True, type=Path)
parser.add_argument('--output', required=True, type=Path)
args = parser.parse_args()
ROOT = args.output.absolute()
ROOT.mkdir(parents=True, exist_ok=False)
PYTHON = str(args.python.absolute())
VENV = Path(PYTHON).parent.parent
EXE = str(Path(PYTHON).parent / ('otel-hook.exe' if os.name == 'nt' else 'otel-hook'))
BASELINE = args.baseline_wheel.absolute()
WHEEL = args.candidate_wheel.absolute()
records = []
lock = threading.Lock()
AUTH = 'Bearer synthetic-receiver-fixture'
credentials = {'password':'S3cr3tPass','github_token':'ghp_1234567890abcdefghijklmnopqrstuvwxyzAB','aws_key_id':'AKIAIOSFODNN7EXAMPLE','api_key':'tiny-api-value','structured_password':'short-field-pass',
               'quoted_password':'quoted-short-pass','assignment':'tiny-assignment','header':'tiny-bearer'}
command_credentials = {'password','github_token','aws_key_id','quoted_password','assignment','header'}
commands = [f"curl -u admin:{credentials['password']} https://internal.example/api",f"export GITHUB_TOKEN={credentials['github_token']} && git push",f"aws s3 ls --access-key {credentials['aws_key_id']}",
            f'curl -u "user:{credentials["quoted_password"]}" https://example.test',
            f'API_KEY={credentials["assignment"]} true', f'curl -H "Authorization: Bearer {credentials["header"]}" https://example.test']

def save(protocol, signal, request, authenticated):
    with lock:
        records.append({'protocol':protocol,'signal':signal,'authenticated':authenticated,'body':MessageToDict(request),'wire':request.SerializeToString()})

class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers['Content-Length']))
        if self.headers.get('Content-Encoding') == 'gzip':
            body = gzip.decompress(body)
        if self.path == '/v1/traces':
            signal, request, response = 'traces', trace_pb.ExportTraceServiceRequest.FromString(body), trace_pb.ExportTraceServiceResponse()
        elif self.path == '/v1/logs':
            signal, request, response = 'logs', logs_pb.ExportLogsServiceRequest.FromString(body), logs_pb.ExportLogsServiceResponse()
        else:
            self.send_error(404)
            return
        save('http/protobuf', signal, request, self.headers.get('Authorization') == AUTH)
        encoded = response.SerializeToString()
        self.send_response(200)
        self.send_header('Content-Type','application/x-protobuf')
        self.send_header('Content-Length',str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)
    def log_message(self,*args):
        pass

class TraceReceiver(trace_grpc.TraceServiceServicer):
    def Export(self, request, context):
        save('grpc','traces',request,dict(context.invocation_metadata()).get('authorization') == AUTH)
        return trace_pb.ExportTraceServiceResponse()

class LogReceiver(logs_grpc.LogsServiceServicer):
    def Export(self, request, context):
        save('grpc','logs',request,dict(context.invocation_metadata()).get('authorization') == AUTH)
        return logs_pb.ExportLogsServiceResponse()

http = ThreadingHTTPServer(('127.0.0.1',0),Handler)
http_thread = threading.Thread(target=http.serve_forever,daemon=True)
http_thread.start()
grpc_server = grpc.server(concurrent.futures.ThreadPoolExecutor(max_workers=4))
trace_grpc.add_TraceServiceServicer_to_server(TraceReceiver(),grpc_server)
logs_grpc.add_LogsServiceServicer_to_server(LogReceiver(),grpc_server)
grpc_port = grpc_server.add_insecure_port('127.0.0.1:0')
assert grpc_port
grpc_server.start()

project = ROOT / 'project'
(project / '.git').mkdir(parents=True)
settings_path = project / '.claude/settings.json'
settings_path.parent.mkdir()
settings_path.write_text(json.dumps({'permissions':{'allow':['Bash(echo fixture)']},'hooks':{'SessionStart':[{'hooks':[{'type':'command','command':'echo user-owned-hook'}]}]}}))
base_env = {k:v for k,v in os.environ.items() if not k.startswith(('OTEL_','IDE_OTEL_')) and k not in ('TRACEPARENT','TRACESTATE','PYTHONPATH')}
base_env['PATH'] = str(VENV / 'bin') + os.pathsep + base_env['PATH']
base_env['NO_PROXY'] = base_env.get('NO_PROXY','') + ',127.0.0.1,localhost'
base_env['no_proxy'] = base_env.get('no_proxy','') + ',127.0.0.1,localhost'

def prepare(protocol):
    hook_home = ROOT / protocol.replace('/','-')
    hook_home.mkdir()
    (hook_home / '.venv').symlink_to(VENV, target_is_directory=True)
    config = hook_home / 'otel_config.json'
    env = dict(base_env, IDE_OTEL_HOOK_HOME=str(hook_home), IDE_OTEL_CONFIG=str(config), IDE_OTEL_IDE_NAME='claude')
    endpoint = f'http://127.0.0.1:{http.server_port}/v1/traces' if protocol == 'http/protobuf' else f'http://127.0.0.1:{grpc_port}'
    settings = {'OTEL_EXPORTER_OTLP_ENDPOINT':endpoint,'OTEL_EXPORTER_OTLP_PROTOCOL':protocol,
        'OTEL_EXPORTER_OTLP_HEADERS':f'authorization={AUTH}','OTEL_EXPORTER_OTLP_INSECURE':'true',
        'OTEL_SERVICE_NAME':'standalone-upgrade-receiver','OTEL_RESOURCE_ATTRIBUTES':'deployment.environment.name=synthetic-upgrade-test',
        'IDE_OTEL_BATCH_ON_STOP':'true','IDE_OTEL_LOCAL_SPANS':'true','IDE_OTEL_DISABLE_BATCH':'true',
        'IDE_OTEL_ENABLE_LOGS':'true','IDE_OTEL_CAPTURE_TEXT':'false','IDE_OTEL_CAPTURE_CONVERSATION_CONTENT':'false',
        'IDE_OTEL_CAPTURE_TOOL_INPUT_CONTENT':'false','IDE_OTEL_CAPTURE_TOOL_DEFINITIONS':'false','IDE_OTEL_MASK_PROMPTS':'false',
        'IDE_OTEL_LOG_LEVEL':'WARNING','IDE_OTEL_LOG_FILE':str(hook_home / 'diagnostic.log')}
    config.write_text(json.dumps(settings,indent=2))
    return {'home':hook_home,'config':config,'env':env,'settings':settings,'original':config.read_bytes()}

contexts = {protocol:prepare(protocol) for protocol in ('http/protobuf','grpc')}

def call(args, env, payload=None, timeout=15):
    result = subprocess.run([EXE,*args],input=json.dumps(payload) if payload is not None else None,capture_output=True,text=True,env=env,cwd=project,timeout=timeout)
    assert result.returncode == 0,(args,result.returncode,result.stderr[-2000:])
    return result

summaries = []

def replay(label, context, capture=None, mask=False, expected_leak=False, provider='claude'):
    settings = dict(context['settings'])
    if capture is not None:
        settings['capture'] = capture
    context['config'].write_text(json.dumps(settings,indent=2))
    env = dict(context['env'],IDE_OTEL_MASK_PROMPTS=str(mask).lower())
    sid = label.replace('/','-')
    events = [{'hook_event_name':'SessionStart','session_id':sid},{'hook_event_name':'UserPromptSubmit','session_id':sid,'prompt':'synthetic receiver test'}]
    for i, command in enumerate(commands):
        for event in ('PreToolUse','PostToolUse'):
            events.append({'hook_event_name':event,'session_id':sid,'tool_name':'Bash','tool_use_id':f'call-{i}','tool_input':{'command':command, 'nested':{'apiKey':credentials['api_key'], 'password':credentials['structured_password']}}})
    events += [{'hook_event_name':'Stop','session_id':sid,'model':'claude-test','usage':{'input_tokens':100,'output_tokens':20}}, {'hook_event_name':'SessionEnd','session_id':sid}]
    if provider == 'copilot':
        names = {'SessionStart':'sessionStart','UserPromptSubmit':'userPromptSubmitted','PreToolUse':'preToolUse',
                 'PostToolUse':'postToolUse','Stop':'agentStop','SessionEnd':'sessionEnd'}
        for event in events:
            event['hook_event_name'] = names[event['hook_event_name']]
            event['sessionId'] = event.pop('session_id')
            if 'tool_name' in event:
                event['toolName'] = event.pop('tool_name')
            if 'tool_input' in event:
                event['toolArgs'] = json.dumps(event.pop('tool_input'))
    with lock:
        start = len(records)
    elapsed = []
    for event in events:
        started = time.monotonic()
        payload = dict(event)
        cli_args = ['--copilot', '--event', payload.pop('hook_event_name')] if provider == 'copilot' else []
        result = call(cli_args,env,payload)
        elapsed.append(time.monotonic()-started)
        assert not any(v in result.stdout for v in credentials.values())
    with lock:
        received = list(records[start:])
    traces = [span for record in received if record['signal']=='traces' for resource in record['body'].get('resourceSpans',[]) for scope in resource.get('scopeSpans',[]) for span in scope.get('spans',[])]
    logs = [log for record in received if record['signal']=='logs' for resource in record['body'].get('resourceLogs',[]) for scope in resource.get('scopeLogs',[]) for log in scope.get('logRecords',[])]
    assert traces and logs, (label,len(received),len(traces),len(logs))
    assert all(record['authenticated'] for record in received),label
    trace_wire = b''.join(record['wire'] for record in received if record['signal']=='traces')
    log_wire = b''.join(record['wire'] for record in received if record['signal']=='logs')
    trace_leaks = [key for key,value in credentials.items() if value.encode() in trace_wire]
    log_leaks = [key for key,value in credentials.items() if value.encode() in log_wire]
    expected = set(credentials) if label.startswith('candidate') else command_credentials
    assert (set(trace_leaks) == expected if expected_leak else not trace_leaks),(label,trace_leaks)
    if not expected_leak:
        assert not log_leaks,(label,log_leaks)
    attrs = {item['key'] for span in traces for item in span.get('attributes',[])}
    if label.startswith('candidate'):
        assert 'gen_ai.tool.call.id' in attrs and 'gen_ai.tool.name' in attrs and 'o11y.client.session_id' in attrs,label
        assert not any(key.startswith('gen_ai.client.') for key in attrs),label
        original = json.dumps({'command':commands[0], 'nested':{'apiKey':credentials['api_key'], 'password':credentials['structured_password']}})
        expected_hash = hashlib.sha256(original.encode()).hexdigest()
        assert any(item['key'] == 'o11y.client.tool.input.sha256' and item['value'].get('stringValue') == expected_hash for span in traces for item in span.get('attributes',[])),label
    resource_attrs = [item for record in received if record['signal']=='traces' for resource in record['body'].get('resourceSpans',[]) for item in resource.get('resource',{}).get('attributes',[])]
    assert any(item['key']=='service.name' and item['value'].get('stringValue')=='standalone-upgrade-receiver' for item in resource_attrs),label
    summary = {'case':label,'span_count':len(traces),'log_count':len(logs),'authentication_preserved':True,'trace_credentials':trace_leaks,'log_credentials':log_leaks,'max_hook_seconds':round(max(elapsed),3)}
    summaries.append(summary)
    print(json.dumps(summary),flush=True)
    return summary

def install(wheel, expected_version):
    installed = subprocess.run([PYTHON, '-m', 'pip', 'install', '--quiet', '--no-index', '--no-deps', '--force-reinstall', str(wheel)], capture_output=True, text=True, timeout=60, cwd=project)
    assert installed.returncode == 0, installed.stderr
    version = subprocess.check_output([PYTHON, '-c', 'import importlib.metadata; print(importlib.metadata.version("opentelemetry-hooks"))'], text=True, cwd=project).strip()
    assert version == expected_version, version
    return version

try:
    install(BASELINE, '0.15.0')
    call(['setup','--agent','claude','--no-global','--cwd',str(project)],contexts['http/protobuf']['env'])
    before = json.loads(settings_path.read_text())
    replay('baseline-full-http',contexts['http/protobuf'],capture={'mode':'full'},mask=False,expected_leak=True)
    for context in contexts.values():
        context['config'].write_bytes(context['original'])
    version = install(WHEEL, '0.16.0')
    assert json.loads(settings_path.read_text())==before,'package upgrade changed registrations'
    for context in contexts.values():
        assert context['config'].read_bytes()==context['original'],'package upgrade changed config'
    call(['setup','--agent','claude','--no-global','--cwd',str(project)],contexts['http/protobuf']['env'])
    refreshed = json.loads(settings_path.read_text())
    call(['setup','--agent','claude','--no-global','--cwd',str(project)],contexts['http/protobuf']['env'])
    assert json.loads(settings_path.read_text())==refreshed,'setup is not idempotent'
    assert refreshed['permissions']==before['permissions']
    assert 'echo user-owned-hook' in json.dumps(refreshed)
    for protocol, context in contexts.items():
        for mask in (False,True):
            replay(f'candidate-upgraded-{protocol}-mask-{mask}',context,mask=mask)
        replay(f'candidate-full-{protocol}-mask-True',context,capture={'mode':'full'},mask=True)
        replay(f'candidate-unmasked-{protocol}',context,capture={'mode':'full'},mask=False,expected_leak=True)
        replay(f'candidate-excluded-{protocol}-mask-True',context,capture={'mode':'full','exclude':['command','tool_input.command']},mask=True)
        replay(f'candidate-copilot-masked-{protocol}',context,capture={'mode':'full'},mask=True,provider='copilot')
        replay(f'candidate-copilot-unmasked-{protocol}',context,capture={'mode':'full'},mask=False,expected_leak=True,provider='copilot')
    summary = {'baseline_version':'0.15.0','candidate_version':version,
        'candidate_wheel_sha256':hashlib.sha256(WHEEL.read_bytes()).hexdigest(),
        'baseline_wheel_sha256':hashlib.sha256(BASELINE.read_bytes()).hexdigest(),
        'controller_checkout_sha':subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip(),
        'config_preserved_on_install':True,'registrations_preserved_on_install':True,'setup_idempotent':True,'unrelated_settings_preserved':True,'cases':summaries}
    (ROOT/'summary.json').write_text(json.dumps(summary,indent=2))
    (ROOT/'received.json').write_text(json.dumps([{k:v for k,v in record.items() if k!='wire'} for record in records],indent=2))
    print('PASS evidence_dir='+str(ROOT),flush=True)
finally:
    http.shutdown()
    http.server_close()
    grpc_server.stop(0).wait()
