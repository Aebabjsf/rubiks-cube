import re
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers
from .models import Profile, UserSettings

WCA_ID_REGEX = re.compile(r'^\d{4}[A-Za-z]{4}\d{2}$')
VALID_CUBE_FACES = {'U', 'D', 'F', 'B', 'L', 'R'}
MAX_AVATAR_SIZE_BYTES = 2 * 1024 * 1024  # 2 MB


class ProfileSerializer(serializers.ModelSerializer):
    username = serializers.CharField(source='user.username', read_only=True)
    email = serializers.EmailField(source='user.email', read_only=True)

    class Meta:
        model = Profile
        fields = [
            'id',
            'username',
            'email',
            'nickname',
            'avatar',
            'bio',
            'wca_id',
            'favorite_puzzle',
            'elo_rating',
            'peak_elo',
            'duels_won',
            'duels_lost',
            'win_streak',
            'best_win_streak',
            'best_single_time',
            'total_duels',
            'winrate',
            'created_at',
            'updated_at',
        ]
        read_only_fields = [
            'id', 
            'username', 
            'email', 
            'elo_rating', 
            'peak_elo', 
            'duels_won', 
            'duels_lost', 
            'win_streak', 
            'best_win_streak', 
            'best_single_time', 
            'total_duels', 
            'winrate', 
            'created_at', 
            'updated_at'
        ]

    def validate_wca_id(self, value):
        if value:
            value = value.strip()
            if not WCA_ID_REGEX.match(value):
                raise serializers.ValidationError("Неверный формат WCA ID. Пример корректного: 2018PARK01 (год + 4 буквы + 2 цифры).")
            return value.upper()
        return value

    def validate_avatar(self, value):
        if value and value.size > MAX_AVATAR_SIZE_BYTES:
            raise serializers.ValidationError("Размер аватара не должен превышать 2 МБ.")
        return value


class UserSettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = UserSettings
        fields = [
            'theme',
            'cube_sensitivity',
            'sound_enabled',
            'custom_colors',
            'keybindings',
            'updated_at',
        ]
        read_only_fields = ['updated_at']

    def validate_cube_sensitivity(self, value):
        if value < 0.1 or value > 5.0:
            raise serializers.ValidationError("Чувствительность должна быть в диапазоне от 0.1 до 5.0")
        return value

    def validate_custom_colors(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("custom_colors должен быть словарем цветов для граней U, D, F, B, L, R")
        invalid_faces = set(value.keys()) - VALID_CUBE_FACES
        if invalid_faces:
            raise serializers.ValidationError(f"Недопустимые грани: {', '.join(sorted(invalid_faces))}")
        valid_hex = re.compile(r'^#(?:[0-9a-fA-F]{3}){1,2}$')
        for face, hex_color in value.items():
            if not isinstance(hex_color, str) or not valid_hex.match(hex_color):
                raise serializers.ValidationError(f"Цвет для грани {face} должен быть валидным HEX (например, #FF5800)")
        return value

    def validate_keybindings(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("keybindings должен быть словарем.")
        if len(value) > 30:
            raise serializers.ValidationError("Слишком много привязок клавиш (максимум 30).")
        for k, v in value.items():
            if not isinstance(k, str) or not isinstance(v, str) or len(k) > 20 or len(v) > 30:
                raise serializers.ValidationError("Некорректный формат привязки клавиш.")
        return value


class UserDetailSerializer(serializers.ModelSerializer):
    profile = ProfileSerializer(read_only=True)
    settings = UserSettingsSerializer(read_only=True)

    class Meta:
        model = User
        fields = ['id', 'username', 'email', 'profile', 'settings']
        read_only_fields = ['id', 'username', 'email']


class RegisterSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, min_length=6)
    password_confirm = serializers.CharField(write_only=True)
    nickname = serializers.CharField(required=False, allow_blank=True, max_length=50)
    wca_id = serializers.CharField(required=False, allow_blank=True, max_length=10)

    class Meta:
        model = User
        fields = ['username', 'email', 'password', 'password_confirm', 'nickname', 'wca_id']

    def validate_username(self, value):
        if User.objects.filter(username__iexact=value).exists():
            raise serializers.ValidationError("Пользователь с таким логином уже существует.")
        return value

    def validate_email(self, value):
        if value and User.objects.filter(email__iexact=value).exists():
            raise serializers.ValidationError("Пользователь с таким email уже зарегистрирован.")
        return value

    def validate_wca_id(self, value):
        if value:
            value = value.strip()
            if not WCA_ID_REGEX.match(value):
                raise serializers.ValidationError("Неверный формат WCA ID. Пример корректного: 2018PARK01.")
            return value.upper()
        return value

    def validate(self, attrs):
        if attrs.get('password') != attrs.get('password_confirm'):
            raise serializers.ValidationError({"password_confirm": "Пароли не совпадают."})
        try:
            validate_password(attrs['password'])
        except DjangoValidationError as exc:
            raise serializers.ValidationError({"password": list(exc.messages)})
        return attrs

    def create(self, validated_data):
        validated_data.pop('password_confirm')
        nickname = validated_data.pop('nickname', '')
        wca_id = validated_data.pop('wca_id', '')
        
        user = User.objects.create_user(
            username=validated_data['username'],
            email=validated_data.get('email', ''),
            password=validated_data['password']
        )
        
        # Обновляем профиль данными, если они были переданы при регистрации
        if nickname or wca_id:
            profile = user.profile
            if nickname:
                profile.nickname = nickname
            if wca_id:
                profile.wca_id = wca_id.upper()
            profile.save()
            
        return user
