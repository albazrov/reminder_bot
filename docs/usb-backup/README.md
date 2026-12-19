# Резервное копирование prod на USB через Raspberry Pi

**Инициатор каждого цикла — Raspberry Pi.** В примере cron пользователя `pi` дважды в сутки заказывает комплект у Debian по SSH с принудительной командой, затем скачивает его по SFTP отдельным ключом. Debian не хранит ключ доступа к Pi. При остановленном Pi новый USB-комплект появится после следующего успешного запуска cron. Штатные снимки внутри Debian продолжают работать независимо.

## 1. Подготовить флешку

1. На Pi посмотреть `lsblk -o NAME,SIZE,FSTYPE,UUID,MOUNTPOINTS`, выбрать USB по устройству и UUID. Если флешка уже содержит данные или смонтирована как `/mnt/external_data`, использовать существующее монтирование и **отдельный подкаталог**. Избегать форматирования действующего носителя.
2. Для отдельной флешки в примере точка монтирования `/mnt/reminderbot-usb`. Пример записи в /etc/fstab для ext4: `UUID=<UUID-файловой-системы> /mnt/reminderbot-usb ext4 defaults,nofail,nodev,nosuid 0 2`. Создать точку монтирования, смонтировать целевой том, проверить `findmnt -M /mnt/reminderbot-usb -o SOURCE,FSTYPE,UUID,TARGET`. Для зашифрованного носителя использовать UUID уже открытой файловой системы и проверить порядок разблокировки после перезагрузки.
3. **После проверки монтирования** создать каталог `sudo install -d -o pi -g pi -m 0700 /mnt/reminderbot-usb/reminderbot-prod`. SQLite и Excel содержат персональные данные. Для съёмного носителя предпочтительно шифрование всего тома. Закрытый ключ расшифровки конфигурации хранить отдельно от флешки и Debian. Для каталога назначения используйте обычные каталоги на этом томе без символических ссылок и вложенных монтирований.

## 2. Настроить подготовку комплектов и доступ на Debian

1. Установить `age`, OpenSSH server и стандартные GNU tar, gzip, coreutils, util-linux. В `/etc/reminderbot-backup-recipients` поместить **публичный** age-ключ ответственного за восстановление (root-owned, 0644). Проверить расшифровку тестового файла на доверенном компьютере. Архив конфигурации включает credentials и стандартные локальные JSON. Для используемых внешних CA, нестандартных JSON, сертификатов и прокси заранее определить источник восстановления и добавить их в зашифрованный комплект либо отдельное защищённое хранилище.
2. Создать отдельную группу `reminderbot-read` и технические учётные записи `prod-export-trigger` и `prod-export-read`. У первой рабочий shell для выполнения **только принудительной команды**, у второй доступ только к внутреннему SFTP. Парольный вход для обеих отключить. Для наследования группы экспортных файлов включить пользователя prod в группу чтения и проверить результат от его имени. Команды установки выполняйте из каталога `docs/usb-backup`. На сервере должны существовать `/srv/reminderbot-production/state`, рабочий каталог `prod`, каталог штатных снимков `backup/snapshots/prod`, а также маркер `release/installed` и архив `release/project-<SHA>.tar.gz` для установленного релиза. Подготовьте каталоги экспорта и установите скрипт.

   ```bash
   sudo groupadd --system reminderbot-read
   sudo useradd --system --create-home --shell /bin/sh prod-export-trigger
   sudo useradd --system --no-create-home --home-dir / --shell /usr/sbin/nologin --gid reminderbot-read prod-export-read
   sudo usermod -aG reminderbot-read reminderbot-prod
   sudo install -d -o root -g root -m 0755 /srv/reminderbot-export /usr/local/libexec/reminderbot
   sudo install -d -o reminderbot-prod -g reminderbot-read -m 2750 /srv/reminderbot-export/sets
   sudo install -o root -g root -m 0755 prepare-prod-export.sh /usr/local/libexec/reminderbot/
   ```

   В активном файле credentials рабочего бота задайте `REMINDER_BOT_BACKUP_DIR=/srv/reminderbot-production/backup/snapshots`. Бот добавляет подкаталог `prod` сам. Перед включением cron выполните пробное создание снимка от имени службы. Команда должна вывести путь к готовому снимку в `backup/snapshots/prod`.

   При смене базового каталога прежние снимки остаются на диске. Для восстановления старого снимка скопируйте весь его каталог вместе с `manifest.json` в `<база восстановления>/prod/` в изолированном окружении. Укажите эту базу в `REMINDER_BOT_BACKUP_DIR` его файла credentials и передайте путь к скопированному снимку в `restore-data`. Назначьте владельцем скопированного каталога и всех его файлов пользователя, запускающего восстановление. Установите для каталогов права 0700, для файлов 0600. Исходную копию сохраните до проверки восстановления по разделу 4.

   ```bash
   sudo -u reminderbot-prod bash -ec '
     cd /srv/reminderbot-production/prod
     snapshot=$(SHM_DIR=/srv/reminderbot-production/state bash manage.sh backup-data)
     snapshot=$(realpath -e -- "$snapshot")
     test "$(dirname -- "$snapshot")" = /srv/reminderbot-production/backup/snapshots/prod
     test -s "$snapshot/manifest.json"
     printf "%s\n" "$snapshot"
   '
   ```

3. Через `visudo -f /etc/sudoers.d/reminderbot-export` разрешить одну команду без аргументов:

   ```sudoers
   prod-export-trigger ALL=(reminderbot-prod) NOPASSWD: /usr/local/libexec/reminderbot/prepare-prod-export.sh ""
   ```

4. На Pi под владельцем cron создать два выделенных ключа: `ssh-keygen -t ed25519 -N '' -f ~/.ssh/prod-backup-prepare` и аналогично `~/.ssh/prod-backup-read`. На Debian установить **только публичные ключи** в отдельные root-owned файлы `/etc/ssh/authorized_keys/<имя-пользователя>`. Указать перед ключом `restrict`; при стабильном исходящем адресе Pi можно также задать from. В конце активной конфигурации sshd добавить:

   ```sshconfig
   Match User prod-export-trigger
       AuthorizedKeysFile /etc/ssh/authorized_keys/%u
       AuthenticationMethods publickey
       DisableForwarding yes
       PermitTTY no
       ForceCommand /usr/bin/sudo -n -u reminderbot-prod /usr/local/libexec/reminderbot/prepare-prod-export.sh
   Match User prod-export-read
       AuthorizedKeysFile /etc/ssh/authorized_keys/%u
       AuthenticationMethods publickey
       DisableForwarding yes
       PermitTTY no
       ChrootDirectory /srv/reminderbot-export
       ForceCommand internal-sftp -R -d /sets
   Match all
   ```

   Убедиться, что родительские каталоги chroot принадлежат root и закрыты для записи другим. Проверить `sudo sshd -t`, затем выполнить `sudo systemctl reload ssh` из отдельной административной сессии. Сверить доступ администратора до её закрытия.
5. Скрипт Debian под блокировкой создаёт штатный снимок prod, упаковывает его вместе с manifest, прикладывает архив **установленного SHA** и зашифрованные настройки. Готовый комплект публикуется переименованием каталога. Три последних готовых комплекта остаются доступными для чтения; период хранения штатных снимков самого бота задаётся отдельно. После аварийного выключения проверять незавершённые `.building.*` и доступное место.

## 3. Установить загрузчик и cron на Raspberry Pi

1. В `~pi/.ssh/config` настроить два Host. Замените debian.example.org на адрес вашего Debian. Сверить SSH fingerprint по независимому каналу (например, в консоли Debian), сохранить подтверждённый ключ в known_hosts пользователя pi. Закрытым ключам назначить 0600.

   ```sshconfig
   Host prod-backup-prepare
       User prod-export-trigger
       IdentityFile ~/.ssh/prod-backup-prepare
   Host prod-backup-read
       User prod-export-read
       IdentityFile ~/.ssh/prod-backup-read
   Host prod-backup-prepare prod-backup-read
       HostName debian.example.org
       IdentitiesOnly yes
       StrictHostKeyChecking yes
       BatchMode yes
       ConnectTimeout 15
       ServerAliveInterval 30
       ServerAliveCountMax 3
   ```

2. Установить `pull-prod-to-usb.sh` как `/usr/local/sbin/reminderbot-pull-prod` (root:root, 0755). Создать root-owned файл `/etc/reminderbot-pull.conf` (0644). Пример для отдельной флешки:

   ```bash
   USB_MOUNT=/mnt/reminderbot-usb
   USB_UUID='указать-реальный-UUID'
   MIN_FREE_BYTES=536870912
   ```

   Порог примера — 512 МиБ. Подобрать по фактическому размеру комплекта с запасом. Скрипт сверяет UUID и точку монтирования **до обращения к Debian**. При отсутствии флешки или подмене тома он завершится с ошибкой. Загрузка идёт в скрытый временный каталог на USB, проверяются SHA-256 всех файлов, полное чтение обоих tar.gz и SHA релиза. Только после проверки каталог получает окончательное имя.
   Для другого подкаталога тома укажите `USB_SUBDIR` относительно `USB_MOUNT`. Для отдельной конфигурации SSH укажите `BACKUP_SSH_CONFIG`.

3. Запустить вручную именно от пользователя cron: `sudo -u pi -H /usr/local/sbin/reminderbot-pull-prod`. На флешке должны появиться `reminderbot-prod/<UTC>-<SHA>-<id>/project.tar.gz`, `snapshot.tar.gz`, `config.tar.gz.age`, `commit` и `SHA256SUMS`. Сверить `sha256sum -c SHA256SUMS` внутри комплекта. При выключенной тестовой флешке или заведомо неверном тестовом UUID отдельно проверить отказ и отсутствие копии на SD-карте. Не отключать диск, обслуживающий живой бот.
4. Для двух копий в 03:17 и 15:17 по Германии установите следующую обёртку как `/usr/local/sbin/reminderbot-pull-scheduled` с правами 0755. Она учитывает переход на летнее и зимнее время независимо от часового пояса Raspberry Pi.

   ```bash
   #!/bin/bash
   set -eu
   case $(TZ=Europe/Berlin date +%H:%M) in
       03:17|15:17) ;;
       *) exit 0 ;;
   esac
   /usr/bin/timeout 45m /usr/local/sbin/reminderbot-pull-prod || {
       /usr/bin/logger -p user.err -t reminderbot-pull 'Сбой резервного копирования prod на USB'
       exit 1
   }
   ```

   В crontab пользователя pi добавьте одну строку.

   ```cron
   * * * * * /usr/local/sbin/reminderbot-pull-scheduled
   ```

   Проверить `systemctl is-active cron` и результат **первого запуска по расписанию** через `journalctl -t reminderbot-pull`. Настроить доставку ошибок cron/мониторинга ответственному и сигнал, если последняя успешная копия старше 26 часов. Когда Pi выключен, пропущенный обычным cron запуск можно выполнить вручную после включения.
5. Срок хранения на USB выбрать по измеренному размеру и ёмкости. Например, при двух копиях в сутки для 30 дней нужно место примерно под 60 комплектов плюс запас. Скрипт Pi сохраняет историю, при нехватке места выдаёт ошибку. Удалять только завершённые старые каталоги после проверки свежих и дополнительной копии. Одна флешка остаётся единственной физической точкой отказа для этой истории.

### Проверка версии релиза без sudo

На Pi под пользователем cron выберите **готовый комплект, созданный после
выкладки**. Время в имени каталога указано в UTC. Используйте фактическую
точку монтирования из настроек Pi. В примере установки выше она может
отличаться от действующей. Если свежего комплекта ещё нет, дождитесь cron
или запустите штатный загрузчик из раздела 3 от того же пользователя.

В Bash выполните проверку, указав полный путь к комплекту и SHA события
`push` в `main`. Команды только читают файлы. Нужен установленный Git.

```bash
(
  set -eu
  read -r -p 'Каталог комплекта на USB: ' bundle
  read -r -p 'Ожидаемый SHA main: ' expected
  [[ $expected =~ ^[0-9a-f]{40}$ ]]
  cd -- "$bundle"
  sha256sum project.tar.gz snapshot.tar.gz config.tar.gz.age commit | cmp - SHA256SUMS
  test "$(cat commit)" = "$expected"
  archived=$(git get-tar-commit-id < <(gzip -dc project.tar.gz))
  test "$archived" = "$expected"
  echo "Четыре контрольные суммы и версия $expected подтверждены"
)
```

При несовпадении проверка завершится без строки об успехе. Экспорт на Debian
читает `commit` из `release/installed`. Git извлекает второй идентификатор
из заголовка архива проекта. Совпадение подтверждает версию на момент
экспорта. [Состояние процесса](../PROD_DEPLOY_DEBIAN.md#как-подтвердить-выпуск)
и возможность восстановления данных проверяются отдельно.

## 4. Проверка восстановления с флешки

Раз в месяц и после изменения структуры архива взять **один конкретный комплект** с USB и развернуть в изолированном окружении. Проверить SHA256SUMS, распаковать исходный код в пустой каталог с именем prod, создать новый venv из requirements.txt. Расшифровать конфигурацию на доверенном хосте командой `age -d -i <закрытый-ключ> -o <приватный-каталог>/config.tar.gz config.tar.gz.age`. Назначить владельцем распакованного проекта, конфигурации и снимка пользователя восстановления, каталогам назначить 0700, файлам данных и конфигурации 0600. Переопределить абсолютные пути для репетиции, включая путь к SQLite. Задать в изолированном файле credentials абсолютный путь к базе восстановления через `REMINDER_BOT_BACKUP_DIR`. Создать отдельный приватный каталог состояния репетиции и явно передать его абсолютный путь через `SHM_DIR` при вызове `restore-data`, заменив `SNAPSHOT_ID` именем распакованного снимка, например `SHM_DIR=/srv/reminderbot-rehearsal/state bash manage.sh restore-data /srv/reminderbot-rehearsal/backup/prod/SNAPSHOT_ID`. Подготовить эти каталоги с владельцем пользователя восстановления и правами 0700. Распаковать snapshot.tar.gz в подкаталог `prod` этой базы, указать каталог снимка в restore-data, выполнить integrity_check и сверку графика и состояния. Оставить сетевой запуск рабочего токена выключенным. Зафиксировать дату, SHA, имя комплекта и длительность восстановления.
