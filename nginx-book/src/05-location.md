<!-- part: 第一部分　地基：一个请求怎么被接住 -->
# 第 5 章　location 匹配：五条规则与十几种结果

一个真实的线上问题：

```nginx
server {
    location /static/ {
        root /data/assets;
    }
    location ~* \.(js|css)$ {
        expires 30d;
        add_header Cache-Control "public";
    }
}
```

请求 `/static/app.js` 命中哪个？

答案可能和你想的不一样。而更麻烦的是：**匹配错了不会报错**，请求照常返回 200，只是缓存策略、鉴权、上游全都不对。

## 5.1 五条规则

```text
① location = /path       精确匹配，命中即结束
② location ^~ /prefix/   前缀匹配，命中后不再试正则
③ location ~  regex      正则，区分大小写，按配置顺序
④ location ~* regex      正则，不区分大小写，按配置顺序
⑤ location /prefix/      普通前缀，记住最长的，最后兜底
```

执行顺序：

```text
1. 试 ①（精确）。命中 → 立即使用，结束。
2. 试 ②⑤（所有前缀）。记住最长的那个。
3. 如果最长的前缀带 ^~ → 直接用它，跳过正则。
4. 否则按顺序试 ③④（正则）。第一个命中 → 立即使用，结束。
5. 正则全不命中 → 用第 2 步记住的最长前缀。
6. 连前缀都没有 → 404（除非有 location /）。
```

关键在第 3 步：**`^~` 只有在它是「最长前缀」时才起作用**。

```nginx
location ^~ /static/ { ... }
location /static/images/ { ... }
```

请求 `/static/images/logo.png`：最长前缀是 `/static/images/`（普通前缀，没有 `^~`），所以 `^~` 那条**不生效**，会继续试正则。

## 5.2 回到开头那个问题

```nginx
location /static/ { root /data/assets; }
location ~* \.(js|css)$ { expires 30d; }
```

请求 `/static/app.js`：

```text
① 精确匹配 = 无
② 前缀匹配：/static/ 命中，长度 8，记为最长
③ 最长前缀没有 ^~ → 继续
④ 正则 ~* \.(js|css)$ 命中 → 使用这条
⑤ 结果：走正则 location，root 是默认的 /usr/share/nginx/html
```

所以文件会从 `/usr/share/nginx/html/static/app.js` 找，而不是 `/data/assets/static/app.js`。如果这个路径不存在，返回 404——而你会以为是文件没同步。

修复方式是给前缀加 `^~`：

```nginx
location ^~ /static/ {
    root /data/assets;
}
```

这时候第 ③ 步直接命中，正则不再检查。

::: warn 正则 location 里 proxy_pass 不能带 URI
```nginx
location ~ ^/api/(.*)$ {
    proxy_pass http://backend/$1;    # ← 报错
}
```

`nginx -t` 会报：

```text
"proxy_pass" cannot have URI part in location given by regular expression
```

因为正则 location 没有「固定前缀」可以替换。要么改用前缀 location，要么用 `rewrite ... break` 改好 URI 再 `proxy_pass http://backend`。
:::

## 5.3 `/api` 和 `/api/` 是两个东西

```nginx
location /api  { proxy_pass http://a; }
location /api/ { proxy_pass http://b; }
```

| 请求 | 命中 | 说明 |
|---|---|---|
| `/api` | `/api` | 精确长度相等，`/api/` 不匹配 |
| `/api/` | `/api/` | 更长的前缀优先 |
| `/api/users` | `/api/` | 前缀更长 |
| `/apix` | `/api` | 前缀匹配不要求后面是 `/` |

最后一行是关键：`/apix` 会命中 `location /api`。这在做「按路径前缀分流」时是灾难——`/apiary`、`/apiserver` 全都会进 `location /api`。

所以要写成 `location /api/`，或者用 `location ~ ^/api(/|$)`。

## 5.4 自动补斜杠：301 从哪来的

```nginx
location /docs/ {
    alias /var/www/docs/;
}
```

请求 `/docs`（没有结尾斜杠）会收到 `301 → /docs/`。

这个 301 不是谁配的，是 Nginx 在 `FIND_CONFIG` 阶段自动加的：如果匹配到的 location 是「以 `/` 结尾的前缀 location」，而请求 URI 恰好等于去掉斜杠的前缀，就返回 301 补斜杠。

这个行为有两个副作用：

1. **POST 请求会变成 GET**（301 之后浏览器用 GET 重发），请求体丢失。
2. **如果前面有负载均衡/HTTPS 终结**，301 的 `Location` 头可能是 `http://`，导致降级。

关掉它的方式（1.11.8+）：

```nginx
absolute_redirect off;      # Location 用相对路径
server_name_in_redirect off;
port_in_redirect off;
```

或者干脆不用「目录型 location」，改用 `location = /docs` + `return 301 /docs/` 显式处理。

## 5.5 嵌套 location

`location` 里可以再写 `location`，但前缀必须是父级的子集：

```nginx
location /api/ {
    location /api/v1/ { ... }     # OK，是子集
    location /api/v2/ { ... }     # OK
    location /other/  { ... }     # 报错：outside location "/api/"
}
```

嵌套的实际用途很有限，因为大多数需求用平铺的 location 加最长前缀就能表达。它的一个真实用途是给一组 location 加共同的 `access_log` 或 `limit_req`——但这种情况用 `include` 更清楚。

::: note 命名 location
```nginx
location @fallback {
    proxy_pass http://backup;
}
```

`@name` 不能被外部请求直接命中，只能通过 `try_files`、`error_page`、`rewrite ... last` 内部跳转进入。

它是「兜底」的标准写法：

```nginx
location / {
    try_files $uri $uri/ @fallback;
}
```

注意：命名 location 不参与 FIND_CONFIG 的前缀/正则匹配，只在内部跳转时按名字查找。
:::

## 5.6 用实验验证

`nginx-labs/lab1-location/` 实现了一个匹配引擎，输入一份配置和一批 URI，输出每条 URI 命中了哪个 location、为什么。

```bash
python lab1-location/location.py
```

它会跑一组真实场景：

```text
配置：
  location = /exact          { A }
  location ^~ /static/       { B }
  location /static/images/   { C }
  location ~* \.(js|css)$    { D }
  location /api/             { E }
  location /                 { F }

URI                 命中   原因
/exact              A      精确匹配
/static/app.js      B      ^~ 是最长前缀，跳过正则
/static/images/a.js C      最长前缀是 C（无 ^~），但…见下
/api/users          E      前缀
/apix               F      /api/ 不匹配 /apix，落到 /
```

第三行值得单独说：`/static/images/a.js` 的最长前缀是 `C`（`/static/images/`），它没有 `^~`，所以继续试正则，`D` 命中 `.js$`——**最终命中 D，不是 C**。

这就是「最长前缀不等于最终结果」的典型例子。实验里会把每一步的中间状态打出来，包括「记录的最长前缀是谁」「正则试到第几条命中」。

::: tip 排查 location 命中的三个办法
1. **在响应头里回显**：每个 location 加 `add_header X-Loc "static" always;`，`curl -I` 一看就知道。
2. **看 error.log**：`error_log ... debug;` 会打印 `test location` 和 `using configuration`，能直接看到匹配过程（debug 级别日志量很大，只在排查时开）。
3. **`nginx -T` 对照**：确认实际生效的 location 列表，特别是 include 进来的那些。
:::

---

第一部分到这里结束。你现在应该能回答：请求被谁接住、配置从哪继承、按什么顺序执行、最后命中哪个 location。

第二部分开始讲转发：路径怎么变、头部怎么传、超时怎么算、负载怎么分、缓存怎么命中。
