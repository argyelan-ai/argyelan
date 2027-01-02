$ErrorActionPreference='Stop';$ProgressPreference='SilentlyContinue'
trap{[Environment]::Exit(70)}
$u=New-Object Text.UTF8Encoding $false
$h=[Console]::OpenStandardInput();$h=$h.GetType().GetField('_handle','NonPublic,Instance').GetValue($h)
$i=New-Object IO.StreamReader((New-Object IO.FileStream($h,[IO.FileAccess]::Read,4096,$true)),$u)
$o=New-Object IO.StreamWriter([Console]::OpenStandardOutput(),$u);$o.AutoFlush=$true
$n,$max=$i.ReadLine() -split ' '
$o.WriteLine("$n pid $PID "+(Get-Process -Id $PID).StartTime.ToUniversalTime().Ticks)
$t=$i.ReadLineAsync();$p=$null
try{
$d='[DllImport("kernel32.dll")] public static extern '
Add-Type -Namespace K -Name J -MemberDefinition ($d+'IntPtr CreateJobObject(IntPtr a,IntPtr n);'+$d+'bool SetInformationJobObject(IntPtr j,int c,byte[] b,int l);'+$d+'bool QueryInformationJobObject(IntPtr j,int c,byte[] b,int l,IntPtr r);'+$d+'bool AssignProcessToJobObject(IntPtr j,IntPtr p);'+$d+'bool TerminateJobObject(IntPtr j,uint c);')
$j=[K.J]::CreateJobObject(0,0);$b=New-Object byte[] 144;$b[17]=0x20
if(-not [K.J]::SetInformationJobObject($j,9,$b,144)){throw 'job'}
function Lebt{$a=New-Object byte[] 48;if([K.J]::QueryInformationJobObject($j,1,$a,48,0)){[BitConverter]::ToInt32($a,40)}else{-1}}
if(-not $t.Wait(30000) -or "$($t.Result)" -notmatch '^(\S+) (\S+) (\d+)\.$' -or $matches[1].Length+1+$matches[2].Length -ne $matches[3]){$o.WriteLine("$n end 75 no_script");[Environment]::Exit(75)}
$w=$matches[1];$s=$matches[2]
$q=New-Object Diagnostics.ProcessStartInfo 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe',"-NoProfile -NonInteractive -ExecutionPolicy Bypass -EncodedCommand $w"
$q.UseShellExecute=$false;$q.RedirectStandardInput=$true
$p=[Diagnostics.Process]::Start($q)
if(-not [K.J]::AssignProcessToJobObject($j,$p.Handle) -or (Lebt) -lt 1){throw 'job'}
}catch{try{$p.Kill()}catch{};$o.WriteLine("$n end 70 no_job");[Environment]::Exit(70)}
$p.StandardInput.WriteLine("$s $($s.Length).");$p.StandardInput.Close()
$e=$i.ReadLineAsync();$c=[Diagnostics.Stopwatch]::StartNew();$y='done'
while(-not $p.WaitForExit(100)){if($e.IsCompleted){$y='stopped';break};if($c.Elapsed.TotalSeconds -gt [int]$max){$y='time_limit';break}}
$x=124;if($y -eq 'done'){$x=$p.ExitCode}
$r=(Lebt);[void][K.J]::TerminateJobObject($j,124)
foreach($k in 1..50){if((Lebt) -eq 0){break};Start-Sleep -Milliseconds 100}
if((Lebt) -ne 0){$y='not_ended'}
$o.WriteLine();$o.WriteLine("$n end $x $y $r");[Environment]::Exit($x)
