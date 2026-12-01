#pragma once

// Открытый ключ ECDSA P-256 для проверки подписи прошивки из релиза GitHub.
// Закрытый ключ — только у владельца (~/.sfera/ota_signing_key.pem) и в
// секрете OTA_SIGNING_KEY репозитория. Прошивку без верной подписи плата не
// ставит. Сменили ключ — старые платы надо один раз прошить кабелем.
static const char kOtaPublicKey[] =
    "-----BEGIN PUBLIC KEY-----\n"
    "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEZOHfKnJLwweBYhGSgtvZGZpdTb16\n"
    "p8E3leONmbSdvKFyvpN71NgFW3IZ2hAa21d/OzfkZ8EYPcQpvY2TOwvuJQ==\n"
    "-----END PUBLIC KEY-----\n";
