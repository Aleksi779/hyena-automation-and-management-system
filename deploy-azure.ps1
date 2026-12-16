[CmdletBinding()]
param(
    [switch]$SyncEnv,
    [switch]$CheckOnly
)
$ErrorActionPreference = 'Stop'
$group = 'hyena-bot-rg'
$vm = 'hyena-bot-vm'
$nsg = 'hyena-bot-nsg'
$domain = 'hyena-bot.swedencentral.cloudapp.azure.com'
$target = "hyenaadmin@$domain"
$root = $PSScriptRoot
$key = Join-Path $root '.azure\hyena-ed25519'
$knownHosts = Join-Path $root '.azure\known_hosts'
$runId = [guid]::NewGuid().ToString('N')
$upload = "/home/hyenaadmin/.hyena-upload-$runId"
$rule = "hyena-deploy-$runId"
$opened = $false
$staged = $false
$sshOptions = @('-i', $key, '-o', "UserKnownHostsFile=$knownHosts", '-o', 'StrictHostKeyChecking=yes',
    '-o', 'IdentitiesOnly=yes', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', '-o', 'ServerAliveInterval=15')

function Invoke-AzureCli([string[]]$Params) {
    & az @Params --only-show-errors
    if ($LASTEXITCODE) { throw "Azure CLI failed. Verify az login and the selected subscription." }
}

Push-Location -LiteralPath $root
try {
    $files = @('main.py','ai.py','db.py','flow.py','dashboard_api.py','courier_submit.py',
        'dashboard.html','test_ui.html','demo.py','demo.html','requirements.txt','deploy/dependencies.sh',
        'deploy/hyena-bot.conf','deploy/hyena-bot.service')
    foreach ($path in $files + @('deploy/update.sh')) {
        if (!(Test-Path -LiteralPath $path -PathType Leaf)) { throw "Missing: $path" }
    }
    if (Test-Path -LiteralPath '.\venv\Scripts\python.exe') {
        $modules = $files | Where-Object { $_ -like '*.py' }
        & .\venv\Scripts\python.exe -m py_compile @modules
        if ($LASTEXITCODE) { throw 'Python syntax check failed.' }
    }
    $archive = '.azure\code.tar.gz'
    & tar -czf $archive @files
    if ($LASTEXITCODE) { throw 'Packaging failed.' }
    $contents = @(& tar -tzf $archive)
    if ($LASTEXITCODE -or (Compare-Object $files $contents)) { throw 'Unexpected package contents.' }
    Write-Host 'Package checked. Secrets, sessions, and order photos are excluded.'
    if ($CheckOnly) { return }

    $send = @($archive, 'deploy/update.sh')
    if ($SyncEnv) { $send += '.env' }
    foreach ($path in $send + @($key,$knownHosts)) {
        if (!(Test-Path -LiteralPath $path -PathType Leaf)) { throw "Missing: $path" }
    }
    $machine = Invoke-AzureCli @('vm','show','-g',$group,'-n',$vm,'-d','--query','{state:powerState,fqdn:fqdns,ip:publicIps}','-o','json') | ConvertFrom-Json
    if ($machine.state -ne 'VM running' -or $machine.fqdn -ne $domain -or $machine.ip -ne '20.240.245.249') {
        throw 'Unexpected VM or VM stopped. Check the Azure VM and DNS before continuing.'
    }
    $myIP = (Invoke-RestMethod -Uri 'https://api.ipify.org' -TimeoutSec 15).ToString().Trim()
    $parsed = $null
    if (![Net.IPAddress]::TryParse($myIP,[ref]$parsed) -or $parsed.AddressFamily -ne 'InterNetwork') {
        throw 'Could not determine your public IPv4 address.'
    }
    $ruleArgs = @('-g',$group,'--nsg-name',$nsg,'-n',$rule,'-o','none')
    $opened = $true
    Invoke-AzureCli (@('network','nsg','rule','create') + $ruleArgs + @('--priority','1000','--protocol','Tcp',
        '--direction','Inbound','--access','Allow','--source-address-prefixes',"$myIP/32",'--destination-port-ranges','22'))
    for ($tryNumber = 1; $tryNumber -le 4; $tryNumber++) {
        & ssh @sshOptions $target "umask 077 && mkdir -p '$upload'"
        if (!$LASTEXITCODE) { $staged = $true; break }
        Start-Sleep -Seconds 3
    }
    if (!$staged) { throw 'SSH connection failed.' }
    & scp @sshOptions @send ($target + ':' + $upload + '/')
    if ($LASTEXITCODE) { throw 'Secure upload failed.' }
    & ssh @sshOptions $target "cd '$upload' && sed -i 's/\r$//' update.sh && sudo -n bash update.sh"
    if ($LASTEXITCODE) { throw 'Remote release check failed.' }
} finally {
    try {
        if ($staged) {
            & ssh @sshOptions $target "cd '$upload' && rm -f -- .env dashboard-password.txt update.sh code.tar.gz old-auth old-site old-unit auth && rmdir '$upload'"
            if ($LASTEXITCODE) { Write-Warning "Check private staging directory $upload." }
        }
    } finally {
        Pop-Location
        if ($opened) {
            Invoke-AzureCli (@('network','nsg','rule','delete') + $ruleArgs)
            Write-Host 'Temporary SSH access closed.'
        }
    }
}
$health = Invoke-RestMethod -Uri "https://$domain/health" -TimeoutSec 30
if ($health.status -ne 'ok') { throw 'The public health check failed.' }
Write-Host "Hyena is online: https://$domain/dashboard"
