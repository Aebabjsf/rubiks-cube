import json
import math
import re
import time
from urllib.parse import parse_qs

from channels.generic.websocket import AsyncWebsocketConsumer
from channels.db import database_sync_to_async
from rest_framework_simplejwt.tokens import AccessToken

from .utils import generate_wca_scramble
from .elo import calculate_elo_change, BOT_DEFAULT_ELO
from .verifier import verify_solve

MAX_ACTIVE_ROOMS = 200
STALE_ROOM_TTL_SECONDS = 1800  # 30 минут для пустых комнат
ROOM_CODE_PATTERN = re.compile(r'^[A-Z0-9_-]{1,20}$')

# Хранилище комнат в памяти процесса
ROOMS = {}


def prune_stale_rooms():
    """Удаляет старые пустые комнаты, чтобы исключить утечку памяти."""
    now = time.monotonic()
    stale_codes = [
        code
        for code, room in ROOMS.items()
        if not room.get('players')
        and (now - room.get('created_at', now)) > STALE_ROOM_TTL_SECONDS
    ]
    for code in stale_codes:
        ROOMS.pop(code, None)


def _safe_float(value, default=0.0):
    try:
        num = float(value)
        if not math.isfinite(num) or num < 0:
            return default
        return num
    except (TypeError, ValueError):
        return default


def _safe_int(value, default=0):
    try:
        num = int(value)
        if num < 0 or num > 100000:
            return default
        return num
    except (TypeError, ValueError):
        return default


class DuelConsumer(AsyncWebsocketConsumer):
    async def connect(self):
        self.room_code = self.scope['url_route']['kwargs']['room_code'].upper()
        self.room_group_name = f'duel_{self.room_code}'
        self.player_name = None
        self.authenticated_user_id = None

        if not ROOM_CODE_PATTERN.match(self.room_code):
            await self.close(code=4000)
            return

        # Проверяем опциональный JWT-токен из query string (?token=...)
        query_string = self.scope.get('query_string', b'').decode('utf-8', errors='ignore')
        params = parse_qs(query_string)
        raw_token = (params.get('token') or [None])[0]
        if raw_token:
            try:
                access = AccessToken(raw_token)
                self.authenticated_user_id = int(access['user_id'])
            except Exception:
                self.authenticated_user_id = None

        prune_stale_rooms()
        if self.room_code not in ROOMS:
            if len(ROOMS) >= MAX_ACTIVE_ROOMS:
                await self.close(code=4008)
                return
            ROOMS[self.room_code] = {
                'players': {},
                'scramble': generate_wca_scramble(),
                'status': 'waiting',
                'winner': None,
                'created_at': time.monotonic(),
                'started_at': None,
                'round': 1,
            }

        await self.channel_layer.group_add(
            self.room_group_name,
            self.channel_name
        )
        await self.accept()

        # Сразу отправляем текущее состояние комнаты новому клиенту
        room = ROOMS[self.room_code]
        await self.send(text_data=json.dumps({
            'event': 'room_state',
            'room_state': self.get_room_state(room)
        }))

    async def disconnect(self, close_code):
        room = ROOMS.get(self.room_code)
        if room and self.channel_name in room['players']:
            # Если игрок покидает активный матч 1 на 1 — засчитываем техническую победу оставшемуся
            if room['status'] == 'in_progress' and len(room['players']) == 2:
                other_players = [p for ch, p in room['players'].items() if ch != self.channel_name]
                if other_players and not other_players[0].get('is_bot'):
                    remaining = other_players[0]
                    if not room['winner']:
                        room['winner'] = remaining['name']
                    room['status'] = 'finished'
                    elo_updates = await self.save_match_result(room)
                    await self.channel_layer.group_send(
                        self.room_group_name,
                        {
                            'type': 'broadcast_event',
                            'event': 'player_finished',
                            'player_name': remaining['name'],
                            'time': remaining.get('time') or 0,
                            'moves': remaining.get('moves') or 0,
                            'is_winner': True,
                            'winner': room['winner'],
                            'all_finished': True,
                            'verification': remaining.get('verification') or {
                                'verified': True,
                                'status': 'VERIFIED',
                                'tps': 0.0,
                                'details': 'Техническая победа (соперник покинул матч)',
                            },
                            'elo_updates': elo_updates,
                            'room_state': self.get_room_state(room),
                        }
                    )

            player_info = room['players'].pop(self.channel_name)

            await self.channel_layer.group_send(
                self.room_group_name,
                {
                    'type': 'broadcast_event',
                    'event': 'player_left',
                    'player_name': player_info['name'],
                    'room_state': self.get_room_state(room)
                }
            )

            # Если живых игроков не осталось, удаляем комнату
            human_players = [p for p in room['players'].values() if not p.get('is_bot')]
            if not human_players:
                ROOMS.pop(self.room_code, None)

        await self.channel_layer.group_discard(
            self.room_group_name,
            self.channel_name
        )

    async def receive(self, text_data):
        if len(text_data) > 4096:
            return
        try:
            data = json.loads(text_data)
            if not isinstance(data, dict):
                return
        except Exception:
            return

        action = data.get('action')
        room = ROOMS.get(self.room_code)
        if not room:
            return

        if action == 'join':
            raw_name = str(data.get('player_name', '')).strip()[:50] or 'Спидкубер'

            # Если уже 2 живых игрока и это новый клиент — не пускаем в игроки
            human_keys = [ch for ch, p in room['players'].items() if not p.get('is_bot')]
            if len(human_keys) >= 2 and self.channel_name not in room['players']:
                await self.send(text_data=json.dumps({
                    'event': 'room_full',
                    'message': 'Комната уже заполнена (максимум 2 игрока).'
                }))
                return

            # Если в комнате был бот, убираем его, освобождая слот для живого соперника
            bot_keys = [ch for ch, p in room['players'].items() if p.get('is_bot')]
            for bk in bot_keys:
                del room['players'][bk]

            # Устраняем коллизию одинаковых имен в одной комнате
            existing_names = [p['name'] for ch, p in room['players'].items() if ch != self.channel_name]
            player_name = raw_name
            if player_name in existing_names:
                count = 2
                while f"{raw_name} #{count}" in existing_names:
                    count += 1
                player_name = f"{raw_name} #{count}"

            self.player_name = player_name

            room['players'][self.channel_name] = {
                'id': self.channel_name,
                'user_id': self.authenticated_user_id,
                'name': player_name,
                'ready': False,
                'time': None,
                'moves': 0,
                'finished': False,
                'is_bot': False,
            }

            await self.send(text_data=json.dumps({
                'event': 'joined_success',
                'assigned_name': player_name,
                'my_id': self.channel_name,
            }))

            await self.channel_layer.group_send(
                self.room_group_name,
                {
                    'type': 'broadcast_event',
                    'event': 'room_state',
                    'room_state': self.get_room_state(room)
                }
            )
            return

        # Все остальные действия доступны только участникам комнаты
        if self.channel_name not in room['players']:
            return

        if action == 'add_bot':
            bot_channel = f"bot_{self.room_code}"
            if bot_channel not in room['players'] and len(room['players']) < 2 and room['status'] == 'waiting':
                room['players'][bot_channel] = {
                    'id': bot_channel,
                    'user_id': None,
                    'name': 'Бот Speedy3x3 (AI)',
                    'ready': True,
                    'time': None,
                    'moves': 0,
                    'finished': False,
                    'is_bot': True,
                }
                # Если игрок уже нажал «Готов» до добавления бота — сразу запускаем матч
                if len(room['players']) == 2 and all(p['ready'] for p in room['players'].values()):
                    countdown_sec = 3
                    room['status'] = 'in_progress'
                    room['scramble'] = generate_wca_scramble()
                    room['winner'] = None
                    room['started_at'] = time.monotonic() + countdown_sec
                    for p in room['players'].values():
                        p['finished'] = False
                        p['time'] = None
                        p['moves'] = 0
                        p.pop('verification', None)
                    await self.channel_layer.group_send(
                        self.room_group_name,
                        {
                            'type': 'broadcast_event',
                            'event': 'match_starting',
                            'scramble': room['scramble'],
                            'countdown': countdown_sec,
                            'room_state': self.get_room_state(room)
                        }
                    )
                else:
                    await self.channel_layer.group_send(
                        self.room_group_name,
                        {
                            'type': 'broadcast_event',
                            'event': 'room_state',
                            'room_state': self.get_room_state(room)
                        }
                    )

        elif action == 'ready':
            if room['status'] != 'waiting':
                return
            room['players'][self.channel_name]['ready'] = True

            for p in room['players'].values():
                if p.get('is_bot'):
                    p['ready'] = True

            ready_count = sum(1 for p in room['players'].values() if p['ready'])
            if len(room['players']) == 2 and ready_count == 2:
                countdown_sec = 3
                room['status'] = 'in_progress'
                room['scramble'] = generate_wca_scramble()
                room['winner'] = None
                room['started_at'] = time.monotonic() + countdown_sec
                for p in room['players'].values():
                    p['finished'] = False
                    p['time'] = None
                    p['moves'] = 0
                    p.pop('verification', None)

                await self.channel_layer.group_send(
                    self.room_group_name,
                    {
                        'type': 'broadcast_event',
                        'event': 'match_starting',
                        'scramble': room['scramble'],
                        'countdown': countdown_sec,
                        'room_state': self.get_room_state(room)
                    }
                )
            else:
                await self.channel_layer.group_send(
                    self.room_group_name,
                    {
                        'type': 'broadcast_event',
                        'event': 'room_state',
                        'room_state': self.get_room_state(room)
                    }
                )

        elif action == 'progress':
            if room['status'] != 'in_progress':
                return
            moves = _safe_int(data.get('moves', 0))
            elapsed_time = _safe_float(data.get('time', 0))
            move_str = data.get('move')
            if move_str is not None:
                move_str = str(move_str)[:4]

            room['players'][self.channel_name]['moves'] = moves
            room['players'][self.channel_name]['time'] = elapsed_time

            await self.channel_layer.group_send(
                self.room_group_name,
                {
                    'type': 'broadcast_event',
                    'event': 'opponent_progress',
                    'sender': self.player_name,
                    'moves': moves,
                    'time': elapsed_time,
                    'move': move_str
                }
            )

        elif action == 'bot_progress':
            bot_channel = f"bot_{self.room_code}"
            if room['status'] != 'in_progress' or bot_channel not in room['players']:
                return
            moves = _safe_int(data.get('moves', 0))
            elapsed_time = _safe_float(data.get('time', 0))
            move_str = data.get('move')
            if move_str is not None:
                move_str = str(move_str)[:4]

            room['players'][bot_channel]['moves'] = moves
            room['players'][bot_channel]['time'] = elapsed_time

            await self.channel_layer.group_send(
                self.room_group_name,
                {
                    'type': 'broadcast_event',
                    'event': 'opponent_progress',
                    'sender': room['players'][bot_channel]['name'],
                    'moves': moves,
                    'time': elapsed_time,
                    'move': move_str
                }
            )

        elif action == 'bot_finish':
            bot_channel = f"bot_{self.room_code}"
            if room['status'] != 'in_progress' or bot_channel not in room['players']:
                return
            b_data = room['players'][bot_channel]
            if b_data['finished']:
                return

            bot_time = _safe_float(data.get('time', 18.0), 18.0)
            bot_moves = _safe_int(data.get('moves', 20), 20)
            b_data['finished'] = True
            b_data['time'] = bot_time
            b_data['moves'] = bot_moves
            bot_tps = round(bot_moves / max(bot_time, 0.01), 2)
            v_res = {
                'verified': True,
                'status': 'VERIFIED',
                'tps': bot_tps,
                'details': f'WCA AI Bot Engine (TPS: {bot_tps})'
            }
            b_data['verification'] = v_res

            is_winner = False
            if not room['winner']:
                room['winner'] = b_data['name']
                is_winner = True

            # Если бот завершил сборку — матч против бота завершается сразу (игрок либо уже закончил, либо DNF/проиграл)
            room['status'] = 'finished'
            all_finished = True
            elo_updates = await self.save_match_result(room)

            await self.channel_layer.group_send(
                self.room_group_name,
                {
                    'type': 'broadcast_event',
                    'event': 'player_finished',
                    'player_name': b_data['name'],
                    'time': bot_time,
                    'moves': bot_moves,
                    'is_winner': is_winner,
                    'winner': room['winner'],
                    'all_finished': all_finished,
                    'verification': v_res,
                    'elo_updates': elo_updates,
                    'room_state': self.get_room_state(room)
                }
            )

        elif action == 'finish':
            if room['status'] != 'in_progress' or len(room['players']) < 2:
                return
            p_data = room['players'][self.channel_name]
            if p_data['finished']:
                return

            client_time = _safe_float(data.get('time', 0))
            moves = _safe_int(data.get('moves', 0))

            # Сверяем время клиента с серверным таймером
            started_at = room.get('started_at')
            if started_at is not None:
                server_elapsed = max(0.0, time.monotonic() - started_at)
                # Если клиент прислал время сильно меньше реально прошедшего (с учётом лага 1.5с) — берём серверное
                final_time = round(max(client_time, server_elapsed - 1.5), 3) if server_elapsed > 0 else client_time
            else:
                final_time = client_time

            p_data['finished'] = True
            p_data['time'] = final_time
            p_data['moves'] = moves

            # Античит валидация сборки
            v_res = verify_solve(final_time, moves, room.get('scramble', ''))
            p_data['verification'] = v_res

            # Неверифицированный результат не может стать победителем
            is_winner = False
            if not room['winner'] and v_res.get('verified', False):
                room['winner'] = self.player_name
                is_winner = True

            has_bot = any(p.get('is_bot') for p in room['players'].values())
            all_finished = has_bot or (len(room['players']) == 2 and all(p['finished'] for p in room['players'].values()))
            elo_updates = None
            if all_finished:
                room['status'] = 'finished'
                elo_updates = await self.save_match_result(room)

            await self.channel_layer.group_send(
                self.room_group_name,
                {
                    'type': 'broadcast_event',
                    'event': 'player_finished',
                    'player_name': self.player_name,
                    'time': final_time,
                    'moves': moves,
                    'is_winner': is_winner,
                    'winner': room['winner'],
                    'all_finished': all_finished,
                    'verification': v_res,
                    'elo_updates': elo_updates,
                    'room_state': self.get_room_state(room)
                }
            )

        elif action == 'rematch':
            room['status'] = 'waiting'
            room['winner'] = None
            room['started_at'] = None
            room['round'] = room.get('round', 1) + 1
            room['scramble'] = generate_wca_scramble()
            for p in room['players'].values():
                p['ready'] = p.get('is_bot', False)
                p['finished'] = False
                p['time'] = None
                p['moves'] = 0
                p.pop('verification', None)

            await self.channel_layer.group_send(
                self.room_group_name,
                {
                    'type': 'broadcast_event',
                    'event': 'rematch_reset',
                    'room_state': self.get_room_state(room)
                }
            )

    async def broadcast_event(self, event):
        await self.send(text_data=json.dumps(event))

    def get_room_state(self, room):
        players_list = []
        for ch, info in room['players'].items():
            players_list.append({
                'id': ch,
                'name': info['name'],
                'ready': info['ready'],
                'finished': info['finished'],
                'time': info['time'],
                'moves': info['moves'],
                'is_bot': info.get('is_bot', False),
            })
        return {
            'room_code': self.room_code,
            'status': room['status'],
            'scramble': room['scramble'],
            'winner': room['winner'],
            'players': players_list,
        }

    @database_sync_to_async
    def save_match_result(self, room):
        from .models import DuelMatch
        from profiles.models import Profile

        players = list(room['players'].values())
        if len(players) < 2:
            return None

        p1_data = players[0]
        p2_data = players[1]

        p1_name = p1_data['name']
        p2_name = p2_data['name']
        is_p1_bot = p1_data.get('is_bot', False)
        is_p2_bot = p2_data.get('is_bot', False)
        is_bot_match = is_p1_bot or is_p2_bot

        p1_time = p1_data.get('time')
        p2_time = p2_data.get('time')
        p1_moves = p1_data.get('moves', 0)
        p2_moves = p2_data.get('moves', 0)

        p1_tps = round(p1_moves / max(p1_time or 1.0, 0.001), 2) if p1_time else 0.0
        p2_tps = round(p2_moves / max(p2_time or 1.0, 0.001), 2) if p2_time else 0.0

        # Античит верификация (незавершивший игрок — DNF, а не читер)
        p1_finished = bool(p1_data.get('finished', False))
        p2_finished = bool(p2_data.get('finished', False))

        v1 = p1_data.get('verification') or (
            verify_solve(p1_time, p1_moves, room.get('scramble', ''))
            if p1_finished
            else {'verified': True, 'status': 'VERIFIED', 'tps': 0.0, 'details': 'DNF (не успел завершить сборку)'}
        )
        v2 = p2_data.get('verification') or (
            verify_solve(p2_time, p2_moves, room.get('scramble', ''))
            if p2_finished
            else {'verified': True, 'status': 'VERIFIED', 'tps': 0.0, 'details': 'DNF (не успел завершить сборку)'}
        )

        p1_verified = bool(v1.get('verified', False))
        p2_verified = bool(v2.get('verified', False))

        status_v = 'VERIFIED'
        if p1_finished and not p1_verified:
            status_v = v1.get('status', 'SUSPICIOUS_TPS')
        elif p2_finished and not p2_verified:
            status_v = v2.get('status', 'SUSPICIOUS_TPS')

        v_details = f"P1: {v1.get('details', '')} | P2: {v2.get('details', '')}"

        # Ищем профиль ТОЛЬКО по подтвержденному JWT user_id (исключает подмену личности!)
        def find_authenticated_profile(player_data):
            if player_data.get('is_bot'):
                return None, BOT_DEFAULT_ELO
            uid = player_data.get('user_id')
            if not uid:
                return None, 1200
            prof = Profile.objects.select_related('user').filter(user_id=uid).first()
            if prof:
                return prof, prof.elo_rating
            return None, 1200

        prof1, elo1_before = find_authenticated_profile(p1_data)
        prof2, elo2_before = find_authenticated_profile(p2_data)

        # Определение результата с учетом античита и DNF
        winner = room.get('winner')
        if not p1_verified and not p2_verified:
            score_a = 0.5
            winner = ''
        elif not p1_verified and p2_verified:
            score_a = 0.0
            winner = p2_name
        elif p1_verified and not p2_verified:
            score_a = 1.0
            winner = p1_name
        elif winner == p1_name:
            score_a = 1.0
        elif winner == p2_name:
            score_a = 0.0
        elif p1_finished and not p2_finished:
            score_a = 1.0
            winner = p1_name
        elif p2_finished and not p1_finished:
            score_a = 0.0
            winner = p2_name
        elif p1_time and p2_time:
            score_a = 1.0 if p1_time < p2_time else (0.5 if p1_time == p2_time else 0.0)
        else:
            score_a = 0.5

        games1 = prof1.total_duels if prof1 else 10
        games2 = prof2.total_duels if prof2 else 10

        d1, d2 = calculate_elo_change(elo1_before, elo2_before, score_a, games1, games2)

        # Обновляем Elo: античит блокирует только накрутку при победе/рекорде, поражения всегда засчитываются
        can_update_p1 = p1_verified or score_a == 0.0
        elo1_after = max(100, elo1_before + d1) if can_update_p1 else elo1_before
        if prof1 and can_update_p1:
            prof1.elo_rating = elo1_after
            prof1.peak_elo = max(prof1.peak_elo, elo1_after)
            if score_a == 1.0:
                prof1.duels_won += 1
                prof1.win_streak += 1
                prof1.best_win_streak = max(prof1.best_win_streak, prof1.win_streak)
            elif score_a == 0.0:
                prof1.duels_lost += 1
                prof1.win_streak = 0
            if p1_finished and p1_verified and p1_time and (prof1.best_single_time is None or p1_time < prof1.best_single_time):
                prof1.best_single_time = round(p1_time, 2)
            prof1.save()

        can_update_p2 = p2_verified or score_a == 1.0
        elo2_after = max(100, elo2_before + d2) if can_update_p2 else elo2_before
        if prof2 and can_update_p2:
            prof2.elo_rating = elo2_after
            prof2.peak_elo = max(prof2.peak_elo, elo2_after)
            if score_a == 0.0:
                prof2.duels_won += 1
                prof2.win_streak += 1
                prof2.best_win_streak = max(prof2.best_win_streak, prof2.win_streak)
            elif score_a == 1.0:
                prof2.duels_lost += 1
                prof2.win_streak = 0
            if p2_finished and p2_verified and p2_time and (prof2.best_single_time is None or p2_time < prof2.best_single_time):
                prof2.best_single_time = round(p2_time, 2)
            prof2.save()

        # Уникальный room_code для реваншей, чтобы не перезаписывать историю матчей
        round_num = room.get('round', 1)
        match_code = self.room_code if round_num == 1 else f"{self.room_code[:14]}-R{round_num}"
        while DuelMatch.objects.filter(room_code=match_code).exists():
            round_num += 1
            match_code = f"{self.room_code[:14]}-R{round_num}"
        room['round'] = round_num

        DuelMatch.objects.create(
            room_code=match_code,
            player1=prof1.user if prof1 else None,
            player2=prof2.user if prof2 else None,
            player1_name=p1_name,
            player2_name=p2_name,
            scramble=room.get('scramble', ''),
            player1_time=p1_time,
            player2_time=p2_time,
            player1_moves=p1_moves,
            player2_moves=p2_moves,
            player1_tps=p1_tps,
            player2_tps=p2_tps,
            p1_elo_before=elo1_before,
            p1_elo_after=elo1_after,
            p2_elo_before=elo2_before,
            p2_elo_after=elo2_after,
            verification_status=status_v[:30],
            verification_details=v_details,
            is_bot_match=is_bot_match,
            winner_name=winner or '',
            status='finished'
        )

        return {
            'p1': {
                'name': p1_name,
                'elo_before': elo1_before,
                'elo_after': elo1_after,
                'delta': elo1_after - elo1_before,
                'tps': p1_tps,
                'verification': v1
            },
            'p2': {
                'name': p2_name,
                'elo_before': elo2_before,
                'elo_after': elo2_after,
                'delta': elo2_after - elo2_before,
                'tps': p2_tps,
                'verification': v2
            }
        }
