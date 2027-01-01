$ProgressPreference='SilentlyContinue'
$u=New-Object Text.UTF8Encoding $false
try{[Console]::OutputEncoding=$u}catch{}
$s=$u.GetString([Convert]::FromBase64String([Console]::In.ReadLine()))
$o=New-Object IO.StreamWriter([Console]::OpenStandardOutput(),$u);$o.AutoFlush=$true
$c=0;$global:LASTEXITCODE=0
try{${function:Skript}=[ScriptBlock]::Create($s);Skript 2>&1|Out-String -Stream -Width 400|%{$o.WriteLine($_.TrimEnd())};$c=$LASTEXITCODE}catch{$o.WriteLine("$_");$c=1}
exit $c
