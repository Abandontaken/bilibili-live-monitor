import argparse
import asyncio
import json
import os
import sys

from .activity import configure_parser as configure_activity
from .activity import main as activity_main
from .anchor_profile import configure_parser as configure_anchor_profile
from .anchor_profile import main as anchor_profile_main
from .audience_log import configure_parser as configure_audience_log
from .audience_log import main as audience_log_main
from .browser import Browser
from .config import load_settings
from .final_model_route import configure_parser as configure_final_model
from .final_model_route import main as final_model_main
from .gift_assets import configure_parser as configure_gift_assets
from .gift_assets import main as gift_assets_main
from .gift_render import configure_parser as configure_gift_render
from .gift_render import main as gift_render_main
from .hot_rank import configure_parser as configure_hot_rank
from .hot_rank import main as hot_rank_main
from .live_checkin import configure_parser as configure_checkin
from .live_checkin import main as checkin_main
from .live_share_control import configure_parser as configure_live_share
from .live_share_control import main as live_share_main
from .media_codec import configure_parser as configure_media_codec
from .media_codec import main as media_codec_main
from .offline_asr import configure_parser
from .offline_asr import main as offline_asr_main
from .pk_bar import configure_parser as configure_pk_bar
from .pk_bar import main as pk_bar_main
from .recording_archive import configure_parser as configure_archive
from .recording_archive import main as archive_main
from .room_discovery import configure_parser as configure_room_discovery
from .room_discovery import main as room_discovery_main
from .rotation import configure_parser as configure_rotation
from .rotation import main as rotation_main
from .trailer import configure_parser as configure_trailer
from .trailer import main as trailer_main
from .trends import configure_parser as configure_trends
from .trends import main as trends_main
from .warehouse import configure_parser as configure_warehouse
from .warehouse import main as warehouse_main


def main():
    parser = argparse.ArgumentParser(description='B站多直播间静音转写')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('serve')
    run = commands.add_parser('run')
    run.add_argument('--until', required=True, help='带时区的绝对截止时间，到时结束所有自管进程')
    commands.add_parser('platform', help='常驻录制平台；目标通过/api/platform管理，SIGTERM优雅关闭')
    discover = commands.add_parser('discover')
    discover.add_argument('--limit', type=int, default=10, choices=range(1, 101))
    configure_parser(commands)
    configure_rotation(commands)
    configure_trends(commands)
    configure_activity(commands)
    configure_audience_log(commands)
    configure_trailer(commands)
    configure_live_share(commands)
    configure_archive(commands)
    configure_media_codec(commands)
    configure_gift_assets(commands)
    configure_gift_render(commands)
    configure_pk_bar(commands)
    configure_warehouse(commands)
    configure_room_discovery(commands)
    configure_hot_rank(commands)
    configure_anchor_profile(commands)
    configure_checkin(commands)
    configure_final_model(commands)
    args = parser.parse_args()
    if args.command == 'final-model':
        return final_model_main(args)
    if args.command == 'audience-log':
        return audience_log_main(args)
    if args.command == 'checkin':
        return checkin_main(args)
    if args.command == 'room-discovery':
        return room_discovery_main(args)
    if args.command == 'hot-rank':
        return hot_rank_main(args)
    if args.command == 'anchor-profile':
        return anchor_profile_main(args)
    if args.command == 'warehouse':
        return warehouse_main(args)
    if args.command == 'pk-bar':
        return pk_bar_main(args)
    if args.command == 'gift-assets':
        return gift_assets_main(args)
    if args.command == 'gift-render':
        return gift_render_main(args)
    if args.command == 'offline-asr':
        return offline_asr_main(args)
    if args.command == 'archive':
        return archive_main(args)
    if args.command == 'media-codec':
        return media_codec_main(args)
    if args.command == 'rotate-live':
        return rotation_main(args)
    if args.command == 'trends':
        return trends_main(args)
    if args.command == 'activity':
        return activity_main(args)
    if args.command == 'trailer':
        return trailer_main(args)
    if args.command == 'live-share':
        return live_share_main(args)
    settings = load_settings()
    if args.command == 'serve':
        import uvicorn

        from .app import create_app
        host = os.getenv('APP_HOST', '127.0.0.1')
        if host not in ('127.0.0.1', 'localhost', '::1'):
            parser.error('当前版本仅支持回环地址监听')
        uvicorn.run(create_app(settings), host=host, port=int(os.getenv('APP_PORT', '8765')),
                    timeout_graceful_shutdown=5)
    elif args.command in ('run', 'platform'):
        from .runtime import run_session
        run_session(settings, args.until if args.command == 'run' else None)
    else:
        async def run():
            if getattr(settings, 'capture_backend', 'cdp') == 'direct':
                from .direct_client import DirectClient
                client = DirectClient(handshake_interval=settings.direct_handshake_interval)
                try:
                    print(json.dumps(await client.discover(args.limit), ensure_ascii=False, indent=2))
                finally:
                    await client.close()
                return
            browser = Browser(settings.cdp_url)
            try:
                print(json.dumps(await browser.discover(args.limit), ensure_ascii=False, indent=2))
            finally:
                await browser.close()
        asyncio.run(run())


if __name__ == '__main__':
    sys.exit(main())
