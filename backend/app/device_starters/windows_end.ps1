$ProgressPreference='SilentlyContinue'
try{$p=Get-Process -Id $N -ErrorAction Stop}catch{if("$($_.FullyQualifiedErrorId)" -like 'NoProcessFoundForGivenId,*'){'gone';exit 0};'unsure';exit 1}
try{$s=$p.StartTime.ToUniversalTime().Ticks}catch{'unsure';exit 1}
if([Math]::Abs($s-$T) -gt 10000000){'other';exit 0}
try{$p.Kill()}catch{}
if($p.WaitForExit(5000)){'ended';exit 0}
'not ended';exit 1
