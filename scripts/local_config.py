#!/usr/bin/env python3
"""从本机 ~/.getnote/config.json 的 paths 段读取真实路径。

真实路径与密钥只存于本机，不进入公开仓库。
发布版脚本用本模块提供的常量代替硬编码占位符。
"""
import json
import os

CONFIG_PATH = os.path.join(os.path.expanduser('~'), '.getnote', 'config.json')


def load_paths():
    with open(CONFIG_PATH, encoding='utf-8') as f:
        return json.load(f).get('paths', {})


def get(key):
    paths = load_paths()
    if key not in paths:
        raise RuntimeError(f'{CONFIG_PATH} 缺少 paths.{key}')
    return paths[key]


USER_HOME = get('user_home')
VAULT = get('vault')
SKILL_DIR = get('skill_dir')
WORKSPACE = get('workspace')
GETNOTE_BIN = get('getnote_bin')
PYTHON = get('python')


def skill_json():
    """读取技能自包含配置并替换其中的路径占位符。"""
    cfg_path = os.path.join(SKILL_DIR, 'audit', 'spellcheck', 'config.json')
    with open(cfg_path, encoding='utf-8') as f:
        cfg = json.load(f)
    cfg['vault'] = VAULT
    cfg['tag_audit_dir'] = os.path.join(SKILL_DIR, 'audit', 'data')
    cfg['spellcheck_dir'] = os.path.join(SKILL_DIR, 'audit', 'spellcheck')
    return cfg
