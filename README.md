# pansou-valid-gate

给 [PanSou](https://github.com/fish2018/pansou) 加的一层「有效链接前置网关」。

## 它解决什么

PanSou 自己只在网页前端按需检测链接，`/api/search` 返回的是原始数据，里面混着已经失效的分享。
这层网关放在 PanSou 前面，对指定调用方（带 Bearer 令牌）做一次过滤：

```
搜索 → 取前 MAX_CHECK 条夸克链接 → 批量送 /api/check/links 检测 → 只返回「链接有效」的前 RETURN_VALID 条
```

* 只检测前几条，凑够数量就停，**不会全量校验**。
* 不带 Bearer 的请求（网页）**原样透传**，行为与直连 PanSou 一致。
* 检测结果复用 PanSou 自带的 24h 缓存，本服务不额外建缓存。
* 检测接口不可用时 **fail-open**：原样返回，不让整条链路挂掉。

## 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `UPSTREAM` | `http://127.0.0.1:8888` | PanSou 地址 |
| `UPSTREAM_AUTH` | 空 | `user:pass`，上游需要 Basic Auth 时填 |
| `LISTEN_HOST` | `127.0.0.1` | 监听地址 |
| `LISTEN_PORT` | `8899` | 监听端口 |
| `GATE_TOKEN` | 空 | 机器人使用的 Bearer 令牌，空则任何 Bearer 都过滤 |
| `RETURN_VALID` | `5` | 最多返回几条有效链接 |
| `MAX_CHECK` | `12` | 最多送检几条 |
| `CHECK_TYPES` | `quark` | 需要检测的网盘类型，逗号分隔 |
| `SEARCH_TIMEOUT` | `30` | 转发搜索的超时（秒） |
| `CHECK_TIMEOUT` | `20` | 检测请求的超时（秒） |

## 运行

只依赖 Python 标准库，无需安装第三方包。

```bash
UPSTREAM=http://127.0.0.1:8888 \
GATE_TOKEN=your-token \
python3 gate.py
```

## 部署（nginx 前置）

```nginx
location = /api/search {
    # 带 Bearer 的请求跳过 Basic Auth（由网关自己校验令牌），其余照旧要登录
    set $gate_auth "PanSou";
    if ($http_authorization ~* "^Bearer .+") {
        set $gate_auth "off";
    }
    auth_basic $gate_auth;
    auth_basic_user_file /etc/nginx/.htpasswd;

    proxy_pass http://127.0.0.1:8899;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header Authorization $http_authorization;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_read_timeout 120s;
    proxy_send_timeout 120s;
}
```

systemd 单元见 `deploy/pansou-valid-gate.service`。

## 验证

```bash
# 过滤生效：返回的都是有效链接
curl -H "Authorization: Bearer $TOKEN" "http://127.0.0.1:8899/api/search?q=流浪地球&limit=3"

# 网页路径：原样返回
curl "http://127.0.0.1:8899/api/search?q=流浪地球"

# 健康检查
curl http://127.0.0.1:8899/health
```

## 回滚

nginx 里把 `proxy_pass http://127.0.0.1:8899` 改回 `http://127.0.0.1:8888` 并 reload 即可，PanSou 本体未做任何改动。
