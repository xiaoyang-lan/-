"""Provider adapters. Standard library only; keys never enter public health data."""
import copy
import email.utils
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

PRESETS = {
    'gemini': {'name': 'Google Gemini', 'baseUrl': 'https://generativelanguage.googleapis.com/v1beta', 'model': 'gemini-3.6-flash', 'format': 'schema', 'interval': 15},
    'ollama': {'name': 'Ollama 本地模型', 'baseUrl': 'http://127.0.0.1:11434', 'model': '', 'format': 'schema', 'interval': 0},
    'deepseek': {'name': 'DeepSeek', 'baseUrl': 'https://api.deepseek.com', 'model': 'deepseek-flash', 'format': 'json', 'interval': 3},
    'compatible': {'name': '其他兼容接口（通义千问等）', 'baseUrl': '', 'model': '', 'format': 'json', 'interval': 3},
    'openai': {'name': 'OpenAI', 'baseUrl': 'https://api.openai.com/v1', 'model': 'gpt-6.2-sol', 'format': 'schema', 'interval': 3},
}


class AIError(RuntimeError):
    def __init__(self, message, code='AI_ERROR', retryable=False, retry_after=0):
        super().__init__(message)
        self.code, self.retryable, self.retry_after = code, retryable, retry_after


def normalize_config(data):
    provider = data.get('provider', 'gemini')
    if provider not in PRESETS:
        raise ValueError('请选择受支持的AI服务商')
    preset = PRESETS[provider]
    base = str(data.get('baseUrl', preset['baseUrl'])).strip().rstrip('/')
    parts = urllib.parse.urlsplit(base)
    try:
        port = parts.port
    except ValueError:
        raise ValueError('接口地址的端口不正确') from None
    if (parts.scheme not in ('https', 'http') or not parts.hostname or parts.username
            or parts.password or parts.query or parts.fragment or any(c.isspace() for c in base)):
        raise ValueError('接口地址应为不含密钥、查询参数的HTTP(S)基础地址')
    local = parts.hostname.lower() in ('localhost', '127.0.0.1', '::1')
    if parts.scheme == 'http' and not local:
        raise ValueError('远程接口请使用HTTPS；HTTP仅供本机模型使用')
    if provider == 'ollama' and not local:
        raise ValueError('本地Ollama模式仅连接localhost或127.0.0.1')
    if base.endswith(('/chat/completions', '/responses', '/api/chat')) or ':generateContent' in base:
        raise ValueError('请填写基础地址，不要包含chat/completions、responses或api/chat')
    model = str(data.get('model', preset['model'])).strip()
    if provider == 'gemini' and model.startswith('models/'):
        model = model[7:]
    if model and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/@+\-]{0,199}', model):
        raise ValueError('模型名称不正确，请填写平台中的模型ID')
    if provider == 'ollama' and model.endswith(('cloud', ':cloud')):
        raise ValueError('本地免费模式请选择已下载的本地模型，不要选择cloud云端模型')
    token = str(data.get('apiKey', '')).strip()
    if any(c.isspace() for c in token) or len(token) > 4096:
        raise ValueError('密钥含有空白或格式不正确')
    if not token and provider != 'ollama':
        raise ValueError('请填写所选服务商的API密钥')
    fmt = data.get('format', preset['format'])
    if fmt not in ('schema', 'json', 'prompt'):
        raise ValueError('输出格式设置不正确')
    try:
        batch = int(data.get('batchSize', 1))
        interval = float(data.get('interval', preset['interval']))
        timeout = int(data.get('timeout', 300 if provider == 'ollama' else 180))
    except (TypeError, ValueError):
        raise ValueError('批次、间隔与超时必须为数字') from None
    if batch not in (1, 2, 3) or not 0 <= interval <= 120 or not 30 <= timeout <= 900:
        raise ValueError('每批1—3项，间隔0—120秒，超时30—900秒')
    return dict(provider=provider, baseUrl=base, model=model, apiKey=token, format=fmt,
                batchSize=batch, interval=interval, timeout=timeout, verified=False)


class Connection:
    def __init__(self, root):
        self.root = Path(root)
        self.path = self.root / '.ai-connection.json'
        self.lock = threading.RLock()
        self.config = self._read()

    def _read(self):
        if self.path.is_file() and not self.path.is_symlink():
            try:
                saved = json.loads(self.path.read_text(encoding='utf-8'))
                if saved.get('disabled'):
                    return None
                return normalize_config(saved)
            except (ValueError, OSError):
                return None
        # Backward compatible import; old keys stay in their original private file.
        old = {}
        envfile = self.root / '.env.local'
        if envfile.is_file() and not envfile.is_symlink():
            for line in envfile.read_text(encoding='utf-8').splitlines():
                m = re.match(r'\s*(?:export\s+)?(OPENAI_API_KEY|OPENAI_MODEL)\s*=\s*(.*?)\s*$', line)
                if m:
                    old[m[1]] = m[2].strip().strip('\"\'')
        token = os.environ.get('OPENAI_API_KEY') or old.get('OPENAI_API_KEY', '')
        if token:
            return normalize_config({'provider': 'openai', 'apiKey': token,
                                     'model': os.environ.get('OPENAI_MODEL') or old.get('OPENAI_MODEL', PRESETS['openai']['model'])})
        return None

    def get(self):
        with self.lock:
            return copy.deepcopy(self.config)

    def public(self):
        c = self.get()
        if c is None:
            c = dict(PRESETS['gemini'], provider='gemini', batchSize=1, timeout=180, verified=False)
        return {**{k: v for k, v in c.items() if k not in ('apiKey', 'name')},
                'providerName': PRESETS[c['provider']]['name'], 'connected': self.config is not None,
                'hasKey': bool(c.get('apiKey')), 'saved': self.path.is_file(),
                'version': 'V3-multi', 'pdf': True}

    def _write(self, data):
        if self.path.is_symlink():
            raise ValueError('私有配置目标不能是符号链接')
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False)
        os.chmod(self.path, 0o600)

    def set(self, config, persist):
        with self.lock:
            # A disabled marker prevents an old OpenAI key reappearing on restart.
            self._write(config if persist else {'disabled': True})
            self.config = copy.deepcopy(config)

    def clear(self):
        with self.lock:
            self._write({'disabled': True})
            self.config = None
            old = self.root / '.env.local'
            if old.is_file() and not old.is_symlink():
                lines = old.read_text(encoding='utf-8').splitlines()
                lines = [s for s in lines if not re.match(r'\s*(?:export\s+)?OPENAI_(API_KEY|MODEL)\s*=', s)]
                if lines:
                    old.write_text('\n'.join(lines) + '\n', encoding='utf-8')
                else:
                    old.unlink()


def safe_detail(value, token=''):
    text = str(value)
    if token:
        text = text.replace(token, '[密钥已隐藏]')
    text = re.sub(r'(?:sk-|AIza)[A-Za-z0-9_\-]{8,}', '[密钥已隐藏]', text)
    return re.sub(r'\s+', ' ', text)[:220]


def http_error(error, config):
    try:
        body = json.loads(error.read(65536))
    except (ValueError, OSError):
        body = {}
    obj = body.get('error', {}) if isinstance(body, dict) else {}
    if not isinstance(obj, dict):
        obj = {'message': str(obj)}
    code = str(obj.get('code') or obj.get('type') or obj.get('status') or '')
    message = safe_detail(obj.get('message', ''), config.get('apiKey', ''))
    alltext = (code + ' ' + json.dumps(obj,ensure_ascii=False)).lower()
    tail = f'（HTTP {error.code}' + (f' / {safe_detail(code,config.get('apiKey',''))}' if code else '') + '）'
    if error.code == 401 or 'api_key_invalid' in alltext or 'invalid_api_key' in alltext:
        return AIError('密钥认证失败：请检查服务商、Key和接口地区是否一致' + tail, 'AUTH')
    if any(s in alltext for s in ('insufficient_quota', 'credit_balance_exhausted', 'insufficient_balance', 'insufficient balance', 'balance is insufficient', 'billing_not_active', 'billing_hard_limit_reached', 'spend_limit', 'usage_limit_exceeded', '余额不足', '欠费')) or error.code == 402:
        return AIError('当前服务商的余额或可用额度不足；可更换有免费额度的模型或本地Ollama，重复重试无效' + tail, 'QUOTA')
    # Gemini zero/daily quota is not a temporary per-minute rate limit.
    if error.code == 429 and any(s in alltext for s in ('limit: 0', 'limit 0', 'perday', 'per_day', 'daily', '每天', '每日')):
        return AIError('该模型免费配额为0或今日配额已用完，请查看服务商配额或更换可用模型' + tail, 'DAILY_QUOTA')
    if error.code in (429, 500, 502, 503, 504):
        retry = 0
        header = error.headers.get('Retry-After', '') if error.headers else ''
        try:
            retry = float(header)
        except ValueError:
            try:
                retry = max(0, email.utils.parsedate_to_datetime(header).timestamp() - time.time())
            except (TypeError, ValueError, OverflowError):
                pass
        return AIError(('请求频率或Token速率受限' if error.code == 429 else '模型服务暂时繁忙') + tail,
                       'RATE_LIMIT' if error.code == 429 else 'UNAVAILABLE', True, retry)
    if error.code == 403:
        return AIError('当前项目、账号权限或服务地区不允许调用此接口' + tail + ('：' + message if message else ''), 'PERMISSION')
    if error.code == 404:
        return AIError('模型或接口地址不存在，请核对模型ID和基础地址；本地模型需先下载' + tail, 'MODEL_NOT_FOUND')
    return AIError('AI请求未被接受' + tail + ('：' + message if message else '，请检查模型、接口地址和输出格式'), 'REQUEST')


class NoRedirect(urllib.request.HTTPRedirectHandler):
    # Do not forward authorization to another host on redirects.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def http_json(config, path, payload=None):
    headers = {'Content-Type': 'application/json', 'Accept': 'application/json'}
    if config['provider'] == 'gemini':
        headers['x-goog-api-key'] = config['apiKey']
    elif config.get('apiKey'):
        headers['Authorization'] = 'Bearer ' + config['apiKey']
    req = urllib.request.Request(config['baseUrl'] + path,
                                 data=json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None,
                                 headers=headers, method='POST' if payload is not None else 'GET')
    try:
        handlers = [NoRedirect()]
        if config['provider'] == 'ollama':
            handlers.append(urllib.request.ProxyHandler({}))
        with urllib.request.build_opener(*handlers).open(req, timeout=config['timeout']) as response:
            return json.load(response)
    except urllib.error.HTTPError as e:
        raise http_error(e, config) from None
    except (urllib.error.URLError, TimeoutError, socket.timeout):
        raise AIError('无法连接AI或请求超时；检查服务地址与网络，本地Ollama须先启动。已完成结果保留', 'NETWORK') from None
    except (json.JSONDecodeError, UnicodeError):
        raise AIError('接口未返回有效JSON；请核对基础地址，不要填写聊天网站网址', 'INVALID_RESPONSE') from None


def list_models(config):
    provider = config['provider']
    if provider == 'gemini':
        rows = []
        path = '/models?pageSize=100'
        for _ in range(10):
            d = http_json(config, path)
            rows.extend(str(m['name']).removeprefix('models/') for m in d.get('models', [])
                        if 'generateContent' in m.get('supportedGenerationMethods', []))
            page = d.get('nextPageToken')
            if not page:
                break
            path = '/models?pageSize=100&pageToken=' + urllib.parse.quote(page, safe='')
    elif provider == 'ollama':
        rows = [m.get('name') for m in http_json(config, '/api/tags').get('models', []) if not str(m.get('name','')).endswith('cloud')]
    else:
        rows = [m.get('id') for m in http_json(config, '/models').get('data', [])]
    return sorted(set(m for m in rows if isinstance(m, str) and m))


def parse_json(text):
    text = text.strip()
    if text.startswith('```'):
        text = re.sub(r'^```(?:json)?\s*', '', text)
        text = re.sub(r'\s*```$', '', text)
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        raise AIError('AI输出未通过JSON校验；请更换支持结构化输出的模型或调整输出格式', 'OUTPUT_FORMAT') from None
    if not isinstance(data, dict):
        raise AIError('AI返回内容应为JSON对象，未写入评分', 'OUTPUT_FORMAT')
    return data


def generate(config, payload):
    provider = config['provider']
    schema = payload['text']['format']['schema']
    system = payload['input'][0]['content']
    user = payload['input'][1]['content']
    max_tokens = payload.get('max_output_tokens', 10000)
    if provider == 'openai':
        outgoing = {**payload, 'model': config['model']}
        # Build from selected model, never keep reasoning parameters from another provider.
        outgoing.pop('reasoning', None)
        if config['model'].startswith(('gpt-5', 'gpt-6', 'o3', 'o4')):
            outgoing['reasoning'] = {'effort': 'medium'}
        if config['format'] != 'schema':
            outgoing['text'] = {'format': {'type': 'json_object'}}
            outgoing['input'] = copy.deepcopy(outgoing['input'])
            outgoing['input'][0]['content'] += '\n只输出JSON，结构：' + json.dumps(schema, ensure_ascii=False)
        d = http_json(config, '/responses', outgoing)
        if d.get('status') != 'completed':
            raise AIError('AI响应未完整完成；可缩小每批指标数后重试', 'INCOMPLETE')
        text = ''.join(p.get('text', '') for out in d.get('output', []) if out.get('type') == 'message'
                       for p in out.get('content', []) if p.get('type') == 'output_text')
    elif provider == 'gemini':
        settings = {'responseMimeType': 'application/json', 'maxOutputTokens': max_tokens}
        if config['format'] == 'schema':
            settings['responseJsonSchema'] = schema
        else:
            system += '\n只输出JSON，结构：' + json.dumps(schema, ensure_ascii=False)
        d = http_json(config, '/models/' + urllib.parse.quote(config['model'], safe='') + ':generateContent',
                      {'systemInstruction': {'parts': [{'text': system}]},
                       'contents': [{'role': 'user', 'parts': [{'text': user}]}], 'generationConfig': settings})
        candidates = d.get('candidates', [])
        if not candidates:
            raise AIError('Gemini未返回候选结果（可能触发内容过滤），未写入评分', 'EMPTY_RESPONSE')
        if candidates[0].get('finishReason') not in (None, 'STOP'):
            raise AIError('Gemini响应未完整完成：' + safe_detail(candidates[0].get('finishReason')) + '；可缩小批次', 'INCOMPLETE')
        text = ''.join(p.get('text', '') for p in candidates[0].get('content', {}).get('parts', []) if not p.get('thought'))
    else:
        # Explicit JSON instruction also works with providers without JSON Schema support.
        system += '\n只输出JSON对象，不要Markdown或解释。必须符合以下结构：\n' + json.dumps(schema, ensure_ascii=False)
        outgoing = {'model': config['model'], 'stream': False,
                    'messages': [{'role': 'system', 'content': system}, {'role': 'user', 'content': user}]}
        if provider == 'ollama':
            if config['format'] != 'prompt':
                outgoing['format'] = schema if config['format'] == 'schema' else 'json'
            outgoing['options'] = {'num_ctx': 32768, 'num_predict': max_tokens}
            d = http_json(config, '/api/chat', outgoing)
            if d.get('done') is not True or d.get('done_reason') == 'length':
                raise AIError('本地模型输出未完整完成，未写入本批评分', 'INCOMPLETE')
            text = d.get('message', {}).get('content', '')
        else:
            outgoing['max_tokens'] = max_tokens
            if config['format'] == 'schema':
                outgoing['response_format'] = {'type': 'json_schema', 'json_schema': {'name': 'governance_assessment', 'strict': True, 'schema': schema}}
            elif config['format'] == 'json':
                outgoing['response_format'] = {'type': 'json_object'}
            d = http_json(config, '/chat/completions', outgoing)
            choices = d.get('choices', [])
            if not choices or choices[0].get('finish_reason') not in (None, 'stop'):
                raise AIError('模型输出未完整完成；可缩小每批指标数或更换模型', 'INCOMPLETE')
            text = choices[0].get('message', {}).get('content', '')
    if not isinstance(text, str) or not text.strip():
        raise AIError('模型未返回有效正文；请检查模型是否支持文本及JSON输出', 'EMPTY_RESPONSE')
    return parse_json(text)


def test_connection(config):
    if not config['model']:
        raise ValueError('请填写模型ID，或先读取可用模型')
    payload = {'model': config['model'], 'input': [
        {'role': 'developer', 'content': '连接测试，只输出JSON对象 {"ok":true}。'},
        {'role': 'user', 'content': '请返回 {"ok":true}'}],
        'text': {'format': {'schema': {'type': 'object', 'properties': {'ok': {'type': 'boolean'}}, 'required': ['ok'], 'additionalProperties': False}}},
        'max_output_tokens': 2048}
    data = generate(config, payload)
    if data.get('ok') is not True:
        raise AIError('模型已响应，但未通过JSON连接测试；原连接保留', 'OUTPUT_FORMAT')
    config['verified'] = True
