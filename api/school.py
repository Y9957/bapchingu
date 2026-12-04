"""학교 구글 계정 확인. 구글이 서명한 ID 토큰을 서버에서 직접 검사한다.

- 학교는 화면이 보낸 값이 아니라 토큰의 hd(구글 워크스페이스 도메인)로 정한다. 학교 주소를 적어 넣은 개인 구글 계정에는 hd가 없다.
- nonce는 게스트 토큰에서 만든다. 남의 ID 토큰을 가로채도 자기 게스트 계정에는 쓸 수 없다.
- 이메일과 이름은 저장하지 않는다. 구글 계정 번호(sub)의 해시만 저장해 한 계정이 두 사람을 인증하지 못하게 한다.
- 뜻하는 것은 '그 학교 구글 계정으로 로그인할 수 있다'까지다. 지금 재학 중이라는 증명은 아니다.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass

import jwt

SCHOOL_DOMAINS = {"kyungsung.ac.kr": "경성대", "pukyong.ac.kr": "부경대"}
ISSUERS = ("https://accounts.google.com", "accounts.google.com")
CERTS_URL = "https://www.googleapis.com/oauth2/v3/certs"


class InvalidToken(Exception):
    pass


class KeysUnavailable(Exception):
    pass


class NotSchoolAccount(Exception):
    pass


@dataclass(frozen=True)
class SchoolAccount:
    school: str
    account_hash: str


def nonce_for(guest_token: str) -> str:
    """화면(index.html)의 계산과 같아야 한다. sessions.token_hash와는 다른 값이다."""
    return hashlib.sha256(f"verify:{guest_token}".encode()).hexdigest()


class GoogleVerifier:
    def __init__(self, client_id: str, keys=None):
        self.client_id = client_id
        self.keys = keys or jwt.PyJWKClient(CERTS_URL, timeout=5)

    def verify(self, credential: str, guest_token: str) -> SchoolAccount:
        try:
            key = self.keys.get_signing_key_from_jwt(credential).key
        except jwt.PyJWKClientConnectionError as e:
            raise KeysUnavailable from e
        except jwt.PyJWTError as e:
            raise InvalidToken from e
        try:
            claims = jwt.decode(credential, key, algorithms=["RS256"], audience=self.client_id,
                                issuer=ISSUERS, leeway=10,
                                options={"require": ["exp", "iat", "aud", "iss", "sub", "nonce"]})
        except jwt.PyJWTError as e:
            raise InvalidToken from e
        if claims["nonce"] != nonce_for(guest_token):
            raise InvalidToken
        school = SCHOOL_DOMAINS.get(str(claims.get("hd", "")).lower())
        if school is None or claims.get("email_verified") is not True:
            raise NotSchoolAccount
        return SchoolAccount(school, hashlib.sha256(f"google:{claims['sub']}".encode()).hexdigest())
