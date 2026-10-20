# Один раз от администратора: задача планировщика, которая перезапускает службу звука Windows.
# Запускать её может обычный пользователь — так Диктовка сама чинит микрофон, «онемевший» после сна
# (бывает на Surface Laptop 7 / Snapdragon: драйвер отдаёт тишину, пока не перезапустить Audiosrv).
#   powershell -ExecutionPolicy Bypass -File audio_fix_setup.ps1            — создать задачу
#   powershell -ExecutionPolicy Bypass -File audio_fix_setup.ps1 -Remove    — удалить
param([switch]$Remove)
$ErrorActionPreference = 'Stop'
$name = 'DictationAudioRestart'

$svc = New-Object -ComObject Schedule.Service
$svc.Connect()
$root = $svc.GetFolder('\')
if ($Remove) {
    $root.DeleteTask($name, 0)
    "Задача $name удалена"
    return
}

$def = $svc.NewTask(0)
$def.RegistrationInfo.Description = 'Диктовка: перезапуск службы звука, когда микрофон отдаёт тишину'
$def.Settings.DisallowStartIfOnBatteries = $false
$def.Settings.StopIfGoingOnBatteries = $false
$def.Settings.ExecutionTimeLimit = 'PT2M'
$def.Settings.MultipleInstances = 2          # уже идёт — второй запуск игнорируется
$def.Principal.UserId = 'S-1-5-18'           # SYSTEM
$def.Principal.RunLevel = 1
$act = $def.Actions.Create(0)
$act.Path = 'powershell.exe'
$act.Arguments = '-NoProfile -WindowStyle Hidden -Command "Restart-Service Audiosrv -Force"'
# Администраторы и SYSTEM — полный доступ, вошедшие пользователи — чтение и запуск
$sddl = 'D:(A;;FA;;;BA)(A;;FA;;;SY)(A;;GRGX;;;AU)'
$root.RegisterTaskDefinition($name, $def, 6, 'SYSTEM', $null, 5, $sddl) | Out-Null
"Задача $name создана"
