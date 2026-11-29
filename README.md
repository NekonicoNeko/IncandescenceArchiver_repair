# IncandescenceArchiver_repair
GPT6 VibeCoding

archive.py  
替换原版  
修正convert使用的safe_filename错误的问题  
修正render-html、clean-html、build-index优先选择convert生成的错误filename文件的问题  
增加了用于fetch-cdx的指定时间范围参数--tweet-after 2020-01-01 --tweet-before 2024-01-01，UTC时间，支持 YYYY-MM-DD 或 YYYYMMDD  
增加了build-index时 未找到 #parentdate 和 无对应 JSON 时的具体文件显示  
修改build-index 兼容了旧版Twitterhtml页面和Twitter API v1 JSON  
取消了【用户更换头像后，虽然 PID 改变，仍然通过用户名或显示名称匹配来复用已有头像】的机制

IncandescenceReader修复版main.js  
替换原版 解决视频无法播放的问题

————————————————————————————

修复头像/推文媒体/状态清洗/HTML图片引用/banner归档

python ../../media_repair.py  
默认自动顺序执行四步修复+banner归档  
子指令：avatar/banner/imgvid/status/html，加--scan仅扫描  
avatar,imgvid:扫描并下载本地缺失资源，imgvid可加--type images/videos  
banner:扫描并下载并归档本地缺失资源,创建banner历史记录
status：备份主状态索引和现有 TXT，按本地文件修正不正确状态，重新生成正确状态 TXT  
html：检测JSON及本地文件存在，但HTML缺失引用的图片，为HTML重新插入缺失的本地图片引用  

python ../../legacy_html_media_repair.py scan/download  
适用于Twitter API v1格式的媒体补下载工具

————————————————————————————

反向查询引用源

python ..\..\find_media_refs.py mediakey/avatarid/tweetid/link

————————————————————————————

补充视频预览图

python ../../preview_image_repair.py scan  
扫描本地缺失资源

python ../../preview_image_repair.py download  
扫描并下载本地缺失资源（不依赖scan）

python ../../preview_image_repair.py convert "G:\工具\webarchived_tweet_downloader\username_archive"  
从 webarchived_tweet_downloader 导入

python ../../preview_image_repair.py runall "G:\工具\webarchived_tweet_downloader\username_archive"  
自动执行导入+下载

————————————————————————————

修复convert已经生成的错误filename  

python ../../fix_convert_media_names.py  
扫描本地错误filename文件

python ../../fix_convert_media_names.py --apply  
回收哈希重复的错误文件、重复文件哈希不同保留大体积版、修正非重复错误文件的文件名、修复HTML和index.json的旧引用并生成备份

python ../../fix_convert_media_names.py --delete-trash  
检查回收站并删除回收文件

python ../../fix_convert_media_names.py --delete-backups  
删除已备份的旧HTML和index

python ../../fix_convert_media_names.py --runall  
自动执行以上四步

python ../../fix_convert_media_names.py --review-issues  
人工检查不能正常处理的文件

python ../../fix_convert_media_names.py --resolve-conflicts  
自动处理conflict文件（人工确认内容后再运行）
