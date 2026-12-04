-- ============================================================
-- 首次启动时自动执行（docker-entrypoint-initdb.d）
-- 注意：只在数据目录为空时执行一次。改了之后要 down -v 才会重跑
-- ============================================================

CREATE TABLE IF NOT EXISTS items (
    id         SERIAL PRIMARY KEY,
    name       VARCHAR(64)  NOT NULL,
    qty        INTEGER      NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ  NOT NULL DEFAULT now()
);

INSERT INTO items (name, qty) VALUES
    ('笔记本', 12),
    ('显示器', 5),
    ('键盘',   30),
    ('鼠标',   48)
ON CONFLICT DO NOTHING;

-- 演示用账号（api 服务连这个库）
-- 真正的生产库不要让应用用超级用户
GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA public TO demo;
GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public TO demo;

-- 一个方便验证的视图
CREATE OR REPLACE VIEW stock_summary AS
SELECT count(*) AS kinds, sum(qty) AS total_qty FROM items;
