#!/bin/bash

source ~/.bashrc 

BASE_DIR="/projects/xhm/modules/monitor/gonghao"

start_date=$(date -d "7 days ago" "+%Y%m%d")
end_date=$(date -d "1 day ago" "+%Y%m%d") 

echo "Last week: $start_date to $end_date"

# 构造输出文件名
output_file="$BASE_DIR/gaopin_week.txt"

# 清空或创建新文件
> "$output_file"

# 循环7天
for i in {0..6}; do
    target_date=$(date -d "$start_date +$i days" +"%Y%m%d")
    file_path="$BASE_DIR/$target_date/gaopin${target_date}.txt"
    
    if [[ -f "$file_path" ]]; then
        echo "Appending $file_path"
        cat "$file_path" >> "$output_file"
    else
        echo "Warning: $file_path not found, skipping."
    fi
done

scp ${output_file} ftpuser@10.252.186.191:/hsh/hzx/JH_zb
