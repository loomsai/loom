use serde::Serialize;

use crate::{Error, ToolFormat};

/// Synchronous model tools on the client's existing worker and connection pool.
#[derive(Clone)]
pub struct AgentTools {
    client: super::Client,
    tools: crate::AgentTools,
}

impl super::Client {
    pub fn tools(&self) -> AgentTools {
        AgentTools {
            client: self.clone(),
            tools: self.template.tools(),
        }
    }
}

impl AgentTools {
    pub fn only(mut self, names: impl IntoIterator<Item = impl AsRef<str>>) -> Result<Self, Error> {
        self.tools = self.tools.only(names)?;
        Ok(self)
    }

    pub fn max_result_chars(mut self, limit: usize) -> Result<Self, Error> {
        self.tools = self.tools.max_result_chars(limit)?;
        Ok(self)
    }

    pub fn definitions(&self, format: ToolFormat) -> Vec<serde_json::Value> {
        self.tools.definitions(format)
    }

    pub fn has(&self, name: &str) -> bool {
        self.tools.has(name)
    }

    /// See [`crate::AgentTools::execute`]. Calls require a thread outside Tokio.
    pub fn execute(&self, name: &str, args: &impl Serialize) -> Result<String, Error> {
        let args = crate::tools::parse_args(args)?;
        let name = name.to_owned();
        let mut tools = self.tools.clone();
        self.client
            .submit(move |client| async move {
                tools.client = client;
                tools.execute(&name, &args).await.map_err(Into::into)
            })
            .map_err(|failure| failure.error)
    }
}
