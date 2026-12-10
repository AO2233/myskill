//! job: long-running commands in tmux terminals that a person and an agent share.

mod cli;
mod core;
mod exec;
mod hook;
mod progress;
mod sys;
mod tmux;
mod top;
mod wait;
mod words;

use clap::{Args, Parser, Subcommand};

pub const EXIT_TABLE: &str = "\
exit status of `job wait` (and `job run -f`):
  the command ended                                   the command's own (128+N when killed by signal N)
  -m matched                                          0
  -t / -i passed, it asks for input, or it stalled    124
  the job is gone                                     125
the first line of the report says which; --json gives it as \"why\".";

#[derive(Parser)]
#[command(name = "job", version, about = "Long-running commands in tmux terminals that you and the agent share.",
          after_help = "NAME is a job's name (this project's newest of that name, else the one project that has it), \
its id, or a unique id prefix.\n`job help TOPIC`: wait, report, files.", disable_help_subcommand = true)]
struct Cli {
    #[command(subcommand)]
    cmd: Cmd,
}

#[derive(Subcommand)]
enum Cmd {
    /// Start a command in a new terminal; returns at once
    #[command(alias = "start")]
    Run(RunArgs),
    /// Block until the job needs you: it ends, asks for input, stalls, or -m matches
    #[command(after_help = EXIT_TABLE)]
    Wait(WaitArgs),
    /// Jobs of this project, one line each
    #[command(alias = "status", alias = "ps", alias = "list")]
    Ls(LsArgs),
    /// Output numbered like cat -n
    #[command(alias = "tail", alias = "logs", alias = "output")]
    Log(LogArgs),
    /// Type into the job's terminal (+ Enter), or send keys such as C-c
    #[command(alias = "input", alias = "type")]
    Send(SendArgs),
    /// Stop the job and everything it started; returns when they are gone
    #[command(alias = "kill", alias = "cancel")]
    Stop(StopArgs),
    /// Run an ended job again, in the same directory
    #[command(alias = "restart", alias = "retry")]
    Rerun(RerunArgs),
    /// Delete ended jobs: files, log, terminal
    #[command(alias = "delete")]
    Rm(RmArgs),
    /// Open the job's terminal (ctrl-b d to leave)
    Attach { name: String },
    /// Live view of every job
    Top,
    /// Help on a topic: wait, report, files
    Help { topic: Option<String> },
    #[command(name = "__exec", hide = true)]
    Exec { dir: std::path::PathBuf },
    #[command(hide = true)]
    Hook { what: String },
    #[command(name = "__adopt", hide = true)]
    Adopt { dir: std::path::PathBuf },
}

#[derive(Args)]
pub struct RunArgs {
    /// Print the output until it ends; exit with its status
    #[arg(short, long)]
    pub follow: bool,
    /// The job's name (or give it as the first word)
    #[arg(short = 'n', long = "name")]
    pub name: Option<String>,
    /// Ignored: jobs always run detached
    #[arg(short = 'd', long = "detach", hide = true)]
    pub detach: bool,
    #[arg(long, hide = true)]
    pub id: Option<String>,
    #[arg(long, hide = true)]
    pub session: Option<String>,
    /// NAME, then the command (one argument: a shell string)
    #[arg(trailing_var_arg = true, allow_hyphen_values = true, value_name = "NAME [--] CMD")]
    pub rest: Vec<String>,
}

#[derive(Args)]
pub struct WaitArgs {
    pub name: String,
    /// Return when a line of output matches
    #[arg(short = 'm', long = "match", alias = "for", alias = "until", alias = "pattern", value_name = "REGEX")]
    pub pattern: Option<String>,
    /// -m looks after this line
    #[arg(short = 'a', long = "after", default_value_t = 0, value_name = "LINE")]
    pub after: usize,
    /// Return after SEC seconds without new output
    #[arg(short = 'i', long = "idle", value_name = "SEC")]
    pub idle: Option<f64>,
    /// Return after SEC seconds
    #[arg(short = 't', long = "timeout", value_name = "SEC")]
    pub timeout: Option<f64>,
    /// Lines of output in the report (0 = all)
    #[arg(short = 'n', long = "lines", default_value_t = 40)]
    pub lines: usize,
    /// One JSON object instead of the report
    #[arg(long)]
    pub json: bool,
    #[arg(long, hide = true)]
    pub past: bool,
}

#[derive(Args)]
pub struct LsArgs {
    /// Only this job (and earlier runs of its name)
    pub name: Option<String>,
    /// Every project
    #[arg(short, long)]
    pub all: bool,
    #[arg(long)]
    pub json: bool,
}

#[derive(Args)]
pub struct LogArgs {
    pub name: String,
    /// Last N lines (0 = all)
    #[arg(short = 'n', long = "lines", default_value_t = 50)]
    pub lines: usize,
    /// Follow until it ends
    #[arg(short, long)]
    pub follow: bool,
}

#[derive(Args)]
pub struct SendArgs {
    pub name: String,
    #[arg(required = true, allow_hyphen_values = true)]
    pub text: Vec<String>,
    /// TEXT are tmux key names: C-c, Up, Enter
    #[arg(short, long)]
    pub keys: bool,
    /// Don't press Enter after TEXT
    #[arg(long)]
    pub no_enter: bool,
}

#[derive(Args)]
pub struct StopArgs {
    #[arg(required = true)]
    pub names: Vec<String>,
    /// SIGKILL after SEC
    #[arg(long, default_value_t = 10.0, value_name = "SEC")]
    pub grace: f64,
}

#[derive(Args)]
pub struct RerunArgs {
    #[arg(short, long)]
    pub follow: bool,
    pub name: String,
    /// A new command (else the same one)
    #[arg(trailing_var_arg = true, allow_hyphen_values = true)]
    pub cmd: Vec<String>,
}

#[derive(Args)]
pub struct RmArgs {
    pub names: Vec<String>,
    /// Every ended job of this project
    #[arg(long)]
    pub ended: bool,
    /// With --ended: only those ended DAYS ago or more
    #[arg(long, value_name = "DAYS")]
    pub older_than: Option<f64>,
}

fn main() {
    // `job ls | head`: end quietly when the reader goes away, like any Unix tool
    unsafe { libc::signal(libc::SIGPIPE, libc::SIG_DFL) };
    let cli = Cli::parse();
    let (sub, res) = match cli.cmd {
        Cmd::Exec { dir } => std::process::exit(exec::main(&dir)),
        Cmd::Adopt { dir } => std::process::exit(exec::adopt(&dir)),
        Cmd::Hook { what } => std::process::exit(hook::main(&what)),
        Cmd::Run(a) => ("run", cli::run(a)),
        Cmd::Wait(a) => ("wait", wait::wait(a)),
        Cmd::Ls(a) => ("ls", cli::ls(a)),
        Cmd::Log(a) => ("log", cli::log(a)),
        Cmd::Send(a) => ("send", cli::send(a)),
        Cmd::Stop(a) => ("stop", cli::stop(a)),
        Cmd::Rerun(a) => ("rerun", cli::rerun(a)),
        Cmd::Rm(a) => ("rm", cli::rm(a)),
        Cmd::Attach { name } => ("attach", cli::attach(&name)),
        Cmd::Top => ("top", top::main()),
        Cmd::Help { topic } => ("help", cli::help(topic.as_deref())),
    };
    let code = match res {
        Ok(c) => c,
        Err(e) => {
            eprintln!("job {sub}: {e}");
            1
        }
    };
    std::process::exit(code);
}
