# Volumio Playlist Studio のバックアップ（ルートの backup.cmd から呼び出す内部スクリプト）
#   解析結果・評価・プレイリストなどのデータを日付付きの ZIP にまとめる。処理の本体は Python（volumio_playlist_studio.backup）
#   -OutputDir を省略すると、保存先のフォルダを選ぶダイアログを表示する（USB メモリや NAS の共有フォルダも選べる）
#   -Yes は確認を省略する（CI・テスト用）。.env は -IncludeEnv を指定したときだけ含める
param([switch]$NoPause, [string]$OutputDir, [switch]$IncludeEnv, [switch]$IncludeDbBackups, [switch]$Yes)

$ErrorActionPreference = "Stop"
# Resolve-Path は UNC パス (\\wsl.localhost\...) に "Microsoft.PowerShell.Core\FileSystem::" を付け ".." も残すため GetFullPath で正規化する
$projectRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot "..\.."))
# \\wsl.localhost\... など UNC 上のフォルダは WSL 側の .venv（Linux 用）と共有されるため、Windows 用の環境は別名にする
$venvName = if ($projectRoot -like "\\*") { ".venv-windows" } else { ".venv" }
Set-Location -LiteralPath $projectRoot

function Finish([int]$code) {
    if (-not $NoPause) {
        Write-Host ""
        Read-Host "Enter キーを押すとこのウィンドウを閉じます" | Out-Null
    }
    exit $code
}

function Fail([string]$message) {
    Write-Host ""
    Write-Host "エラー: $message" -ForegroundColor Red
    Finish 1
}

function Select-OutputFolder {
    Add-Type -AssemblyName System.Windows.Forms
    $dialog = New-Object System.Windows.Forms.FolderBrowserDialog
    $dialog.Description = "バックアップの ZIP を保存するフォルダを選んでください（アプリのフォルダの外。USB メモリや NAS の共有フォルダも選べます）"
    $dialog.ShowNewFolderButton = $true
    # ダイアログがこのウィンドウの後ろに隠れないよう、最前面のフォームを親にする
    $owner = New-Object System.Windows.Forms.Form -Property @{ TopMost = $true }
    try {
        if ($dialog.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { return $dialog.SelectedPath }
        return $null
    } finally {
        $owner.Dispose()
        $dialog.Dispose()
    }
}

try {
    Write-Host "=== Volumio Playlist Studio バックアップ ===" -ForegroundColor Cyan
    $venvPython = Join-Path $projectRoot "$venvName\Scripts\python.exe"
    if (-not (Test-Path $venvPython)) {
        Fail "仮想環境が見つかりません。先に setup.cmd を実行してください。"
    }

    if (-not $OutputDir) {
        Write-Host "ZIP を保存するフォルダを選んでください。"
        $OutputDir = Select-OutputFolder
        if (-not $OutputDir) {
            Write-Host "中止しました。" -ForegroundColor Yellow
            Finish 3
        }
    }

    $env:PYTHONUTF8 = "1"
    # Python は UTF-8 で出力する。PowerShell 5.1 は外部コマンドの出力をコンソールのコードページで読むため、
    # パイプやファイルに出力したときに化けないよう UTF-8 として読ませる
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    $backupArgs = @("-m", "volumio_playlist_studio.backup", "create", "--output", $OutputDir)
    if ($IncludeEnv) { $backupArgs += "--include-env" }
    if ($IncludeDbBackups) { $backupArgs += "--include-db-backups" }
    if ($Yes) { $backupArgs += "--yes" }
    # Python は警告を stderr に出すため、実行中は Stop にしない
    $ErrorActionPreference = "Continue"
    & $venvPython @backupArgs
    $backupExit = $LASTEXITCODE
    $ErrorActionPreference = "Stop"
    # 確認で中止を選んだ場合（終了コード 3）は失敗として扱わず、何も変更していないことを終了コード 3 で伝える
    if ($backupExit -eq 3) { Finish 3 }
    if ($backupExit -ne 0) {
        Fail "バックアップに失敗しました（終了コード $backupExit）。上のメッセージを確認してください。"
    }
    Finish 0
} catch {
    Fail "予期しないエラー: $($_.Exception.Message)"
}
