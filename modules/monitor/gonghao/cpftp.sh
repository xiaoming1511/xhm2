#!/bin/bash

oneDayFile=$(date -d '1 day ago' +"%Y%m%d")
cp /projects/xhm/modules/monitor/gonghao/$oneDayFile/gaopin$oneDayFile.txt /projects/tools/ftp
