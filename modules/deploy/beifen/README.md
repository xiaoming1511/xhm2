# 使用默认更新目录 /app/update/V20260428，部署到指定 IP
python3 beifen.py 10.108.232.134

# 指定自定义更新目录，部署到指定 IP
python3 beifen.py /app/update/V20260425 10.108.232.134

# 指定自定义更新目录，部署到多个目标（组名或 IP 列表，由 parse_ips 解析）
python3 beifen.py /app/update/V20260425 jar_a
